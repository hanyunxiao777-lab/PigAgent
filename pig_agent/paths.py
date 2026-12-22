"""集中定义只读资源、服务状态以及每个账号可使用的文件目录。"""

import hashlib
import os
import re
from pathlib import Path
from uuid import uuid4

from filelock import FileLock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
EXAMPLES_ROOT = PROJECT_ROOT / "examples"
DEFAULT_CONFIG = PROJECT_ROOT / "config.example.ini"
HOME = Path(os.getenv("PIGAGENT_HOME") or Path.home() / ".pigagent").expanduser().resolve()
LOCAL_CONFIG = HOME / "config.ini"
DEFAULT_WORKSPACE = Path(os.getenv("PIGAGENT_WORKSPACE") or HOME / "data").expanduser().resolve()

# 后端只将随机编号和受支持的扩展名写入磁盘，文件名不包含账号或业务信息。
UPLOAD_GROUPS = {
    ".csv": "tables", ".xls": "tables", ".xlsx": "tables",
    ".ped": "genotypes", ".map": "genotypes", ".json": "definitions",
    ".md": "knowledge", ".txt": "knowledge",
}


def account_key(subject: str) -> str:
    """对认证层传来的稳定主体编号做摘要，供文件目录和 MySQL 用户库共同使用。"""
    if not isinstance(subject, str) or not subject.strip() or subject != subject.strip():
        raise ValueError("缺少有效的已登录用户标识")
    return hashlib.sha256(("pigagent:user:v1:" + subject).encode()).hexdigest()[:32]


def directory(path: Path) -> Path:
    """只在指定位置创建目录，避免目录链接将账号文件引向其他工作区。"""
    # 首次并发上传时父目录也可能正在创建，仅对已经存在的路径做严格解析。
    # 从最近的已有父目录向下逐层校验，避免 mkdir 穿过重定向的上级目录。
    if path == path.parent:
        raise ValueError("请将工作目录设为有效的子目录")
    if not path.parent.exists():
        directory(path.parent)
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError("上级工作目录不可重定向")
    path.mkdir(mode=0o700, exist_ok=True)
    if path.resolve(strict=True) != path:
        raise ValueError("工作目录不可重定向")
    return path


class Workspace:
    """将同一数据根目录划分为网站账号和命令行空间。构造时不访问数据库或创建文件。"""

    def __init__(self, base=DEFAULT_WORKSPACE, user_key=None):
        """接收服务端生成的账号摘要。没有账号时，命令行使用独立的 cli 空间。"""
        base = Path(base).expanduser().resolve()
        if user_key is not None and not re.fullmatch("[a-f0-9]{32}", user_key):
            raise ValueError("账号目录编号无效")
        self.root = base / "cli" if user_key is None else base / "users" / user_key
        # 网站方案必须由用户提供权重，禁止从服务账号的命令行配置继承。
        self.weights_file = self.root / "inputs" / "index_weights.json" if user_key is None else None
        self.knowledge = self.root / "knowledge"
        self.locks = self.root / ".locks"
        self.binding = self.root / ".database"

    def matches(self, target: str) -> bool:
        """巡检只接管已绑定当前业务库的目录，跳过未初始化的账号和其他部署的文件。"""
        return (self.binding.is_file() and self.binding.resolve() == self.binding
                and self.binding.read_text(encoding="ascii") == target)

    def bind(self, target: str) -> None:
        """为工作区记录数据库地址摘要，防止切换数据库后批次编号从头计数并覆盖原件。"""
        directory(self.root)
        directory(self.locks)
        with FileLock(str(self.locks / "database.lock"), timeout=10):
            if self.binding.exists() or self.binding.is_symlink():
                if not self.matches(target):
                    raise ValueError("当前工作区已绑定其他业务库，请设置独立的 PIGAGENT_WORKSPACE")
            else:
                # 先写临时文件，巡检进程只能读到完整摘要。
                tmp = self.locks / uuid4().hex
                try:
                    tmp.write_text(target, encoding="ascii")
                    tmp.replace(self.binding)
                finally:
                    tmp.unlink(missing_ok=True)
        for path in (self.root / "datasets", self.root / "runs", self.root / "logs", self.knowledge):
            directory(path)

    def upload_path(self, file_id: str, *, create=False) -> Path:
        """按扩展名分组存取文件，查询时不会创建空目录，也不接受客户端提供的路径。"""
        if not isinstance(file_id, str) or not re.fullmatch(r"[a-f0-9]{32}\.[a-z]+", file_id):
            raise ValueError("上传编号无效")
        group = UPLOAD_GROUPS.get(Path(file_id).suffix)
        if group is None:
            raise ValueError("不支持的文件类型")
        folder = self.root / "uploads" / group
        if create:
            directory(folder)
        path = folder / file_id
        if path.resolve() != path:
            raise ValueError("上传文件不可重定向")
        return path
