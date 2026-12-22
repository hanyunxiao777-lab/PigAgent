"""计算设备选择。嵌入和训练共用 GPU 并发限额，CPU 计算不占用显卡名额。"""

import os
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from time import sleep

from .config import concurrency_limit, load_config

_ledger = ContextVar("resource_ledger",default=None)


@contextmanager
def resource_scope(ledger):
    token = _ledger.set(ledger)
    try:
        yield
    finally:
        _ledger.reset(token)


def preference(value=None):
    """解析设备策略。auto 在显卡或后端不可用时回退，显式 cuda 则要求真正使用显卡。"""
    choice = value if value is not None else os.getenv("PIGAGENT_DEVICE", "auto")
    if choice not in ("auto", "cpu", "cuda"):
        raise ValueError("device 只支持 auto、cpu 或 cuda")
    return choice


def cuda_available():
    """让 PyTorch 检查当前进程可见的 CUDA 设备，兼容无驱动、CPU 构建和用户屏蔽显卡。"""
    try:
        import torch

        return torch.cuda.is_available()
    except (OSError, RuntimeError, ImportError):
        return False


def driver_available():
    """独立探测树模型和 cuML 使用的 CUDA 驱动。安装了 CPU 版 torch 也能使用这些模型的 GPU 后端。"""
    import ctypes

    try:
        # 调用驱动枚举可见设备，尊重进程的 CUDA_VISIBLE_DEVICES 掩码。
        driver = ctypes.WinDLL("nvcuda.dll") if os.name == "nt" else ctypes.CDLL("libcuda.so.1")
        count = ctypes.c_int()
        return (
            driver.cuInit(0) == 0
            and driver.cuDeviceGetCount(ctypes.byref(count)) == 0
            and count.value > 0
        )
    except (AttributeError, OSError):
        return False


def try_slot(resource, *, limit=None, account=None):
    """尝试领取同一服务账号下的一个本机名额。无可用名额时立即返回，避免持有业务库写锁等待。"""
    from filelock import FileLock, Timeout

    if resource not in ("gpu", "worker"):
        raise ValueError("未知计算资源")
    # 用户名额只由服务端身份派生。相同资源的所有进程使用一致的锁名称。
    namespace = resource
    if account is not None:
        from hashlib import sha256

        namespace = "account-" + sha256(account.encode("utf8")).hexdigest()
    if limit is None:
        config = load_config(os.environ.get("PIGAGENT_WORKER_CONFIG"))
        option = "max_active_steps_per_user" if account is not None else resource + "_slots"
        limit = concurrency_limit(config, option)
    if type(limit) is not int or not 1 <= limit <= 16:
        raise ValueError("并发名额应为 1 至 16 的整数")
    for i in range(limit):
        lock = FileLock(str(Path(tempfile.gettempdir()) / f"pigagent-{namespace}-{i}.lock"))
        try:
            lock.acquire(timeout=0)
        except Timeout:
            continue
        return lock
    return None


@contextmanager
def gpu_slot(limit=None):
    """摄取文档、回答问题、模型拟合共用显卡名额。系统文件锁随进程退出释放。"""
    # 等待时复用同一份配置，不在循环内反复读取 INI。
    if limit is None:
        config = load_config(os.environ.get("PIGAGENT_WORKER_CONFIG"))
        limit = concurrency_limit(config, "gpu_slots")
    from threading import Event, Thread
    from time import monotonic
    from pig_agent.agent.harness.resources import ResourceUnavailable
    ledger = _ledger.get()
    reservation = None
    deadline = monotonic()+60
    while True:
        lock = try_slot("gpu",limit=limit)
        if lock:
            try:
                if ledger:
                    reservation = ledger.reserve("gpu",1,global_limit=limit,lease=300)
                break
            except ResourceUnavailable:
                lock.release()
            except Exception:
                lock.release()
                raise
        if monotonic()>=deadline:
            raise ResourceUnavailable("等待 GPU 名额超时")
        sleep(.1)
    stopped, lost = Event(), Event()
    def renew():
        while not stopped.wait(30):
            try:
                ledger.renew(reservation,300)
            except (RuntimeError,OSError):
                lost.set()
                return
    heartbeat = Thread(target=renew,daemon=True) if ledger else None
    if heartbeat:
        heartbeat.start()
    try:
        yield
        if lost.is_set():
            raise ResourceUnavailable("GPU 资源租约失效，结果不可发布")
    finally:
        stopped.set()
        if heartbeat:
            heartbeat.join()
        lock.release()
        if ledger:
            try:
                ledger.settle(reservation)
            except (RuntimeError,OSError):
                # The reservation expires without blocking other work indefinitely.
                pass


class AcceleratorUnavailable(RuntimeError):
    """标记目标设备缺少模型后端或运行库，允许 auto 重建 CPU 模型。"""


def accelerated(call, device=None, *, available=None, gpu_limit=None):
    """执行返回计算值及诊断的回调。仅对硬件相关错误回退一次，参数和数据错误继续上报。"""
    mode = preference(device)
    reason = None
    if mode != "cpu":
        if not (available or cuda_available)():
            reason = "当前后端没有可用的 CUDA 设备"
        else:
            with gpu_slot(gpu_limit):
                try:
                    result, info = call("cuda")
                    return result, dict(info, device="cuda", device_policy=mode)
                except (RuntimeError, OSError) as exc:
                    # 求解器的无效参数、输入维度等错误不能伪装成设备故障。
                    markers = (
                        "cuda",
                        "cudnn",
                        "cublas",
                        "gpu tree learner",
                        "gpu device",
                        "opencl",
                        "not compiled with gpu",
                        "out of memory",
                        "no kernel image",
                        "clbuildprogram",
                    )
                    if not isinstance(exc, AcceleratorUnavailable) and not any(
                        x in str(exc).lower() for x in markers
                    ):
                        raise
                    reason = str(exc).splitlines()[0][:240]
        if mode == "cuda":
            raise AcceleratorUnavailable(reason)
    result, info = call("cpu")
    return result, dict(info, device="cpu", device_policy=mode, device_fallback=reason)
