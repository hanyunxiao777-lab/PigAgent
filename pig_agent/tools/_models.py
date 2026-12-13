"""08 本地求解器。线性模型输出遗传分量，回归器和神经网络按设备策略输出预测值。"""

from graphlib import TopologicalSorter

import numpy as np

from ..devices import AcceleratorUnavailable, accelerated, driver_available
from ._common import number

MODELS = (
    "ablup",
    "gblup",
    "ssgblup",
    "rrblup",
    "kaml",
    "bayes_lasso",
    "bslmm",
    "svr",
    "random_forest",
    "lightgbm",
    "xgboost",
    "ann",
    "dnngp",
)


def model_spec(name):
    """列出单性状适配器的输入契约及输出语义。最低头数只反映数值要求。"""
    if name not in MODELS:
        raise ValueError("模型未注册")
    prediction = name in ("svr", "random_forest", "lightgbm", "xgboost", "ann", "dnngp")
    return dict(
        version="local-1.0",
        requires_pedigree=name in ("ablup", "ssgblup"),
        requires_genotypes=name != "ablup",
        min_training=4 if name == "kaml" else 2,
        estimate_type="PREDICTION" if prediction else "EBV" if name == "ablup" else "GEBV",
    )


def pedigree(pigs, names, *, founders=None):
    """按亲本在前的拓扑顺序递推加性系谱关系 A，再按指定个体顺序取子矩阵。

    保留只作为亲本出现的外部编号，未提供父母信息的创始个体按无关处理。
    完全缺少系谱时不把未知亲缘报告为确定的零。
    """
    graph = {}
    todo = list(names)
    while todo:
        a = todo.pop()
        if a in graph:
            continue
        info = pigs.get(a, {}).get("info", {})
        graph[a] = [info[k] for k in ("sire_id", "dam_id") if info.get(k)]
        todo.extend(graph[a])
    if not any(graph.values()) and not (founders and set(names) <= set(founders)):
        raise ValueError("缺少系谱关系")
    order = list(TopologicalSorter(graph).static_order())
    index = {a: i for i, a in enumerate(order)}
    A = np.eye(len(order))
    for i, a in enumerate(order):
        parents = [index[p] for p in graph[a]]
        for p in parents:
            A[i, :i] += 0.5 * A[p, :i]
        A[:i, i] = A[i, :i]
        if len(parents) == 2:
            A[i, i] += 0.5 * A[parents[0], parents[1]]
    ix = [index[a] for a in names]
    return A[np.ix_(ix, ix)]


def markers(data, names, training):
    """按规范号取剂量，频率与填补均值只来自 training，去掉训练群中无变异的标记。"""
    lookup = {s.animal_id: i for i, s in enumerate(data.samples)}
    raw = data.calls[:, [lookup[a] for a in names]].T
    rows = raw[[names.index(a) for a in training]]
    n = (rows != 3).sum(0)
    mean = np.where(rows == 3, 0, rows).sum(0) / np.maximum(n, 1)
    centered = np.where(raw == 3, 0.0, raw - mean)
    keep = np.any((rows != 3) & (rows != mean), axis=0)
    if not keep.any():
        raise ValueError("训练群没有多态标记")
    freq = mean[keep] / 2
    return centered[:, keep], float((2 * freq * (1 - freq)).sum()), np.flatnonzero(keep)


def single_step(A, G, ix, blend):
    """以基因分型个体的子矩阵替换关系逆矩阵中的对应块，保留未分型个体系谱信息。"""
    if not 0 < number(blend) < 1:
        raise ValueError("系谱混合系数应介于 0 和 1 之间")
    block = np.ix_(ix, ix)
    A22 = A[block]
    inverse = np.linalg.inv(A)
    inverse[block] += np.linalg.inv((1 - blend) * G + blend * A22) - np.linalg.inv(A22)
    return np.linalg.inv(inverse)


def blup(K, y, cov, penalty):
    """给定残差与遗传方差比，用广义最小二乘估计固定效应，返回遗传分量与求解系数。"""
    if number(penalty) <= 0:
        raise ValueError("惩罚系数必须大于零")
    n = len(y)
    V = K[:n, :n] + np.eye(n) * penalty
    X = cov[:n]
    if np.linalg.matrix_rank(X) != X.shape[1] or X.shape[1] >= n:
        raise ValueError("固定效应设计矩阵秩不足或没有剩余自由度")
    weights = np.linalg.solve(V, X)
    fixed = np.linalg.solve(X.T @ weights, weights.T @ y)
    alpha = np.linalg.solve(V, y - X @ fixed)
    return K[:, :n] @ alpha, alpha


def _weighted_kernel(Z, y, n, top, boost):
    """按内层训练群的边际关联排序，为前 top 个标记构造加权关系核。"""
    x = Z - Z[:n].mean(0)
    effects = np.abs(x[:n].T @ (y - y.mean()))
    selected = np.argsort(-effects, kind="stable")[:top]
    weights = np.ones(x.shape[1])
    weights[selected] += boost
    kernel = (x * weights) @ x.T
    denom = np.diag(kernel)[:n].mean()
    if denom <= 0:
        raise ValueError("内层拟合群无标记变异")
    return kernel / denom


def kaml(Z, y, cov, penalty, top=5, boosts=(0, 5, 20)):
    """KAML 的本地加权亲缘核子模型。内层留出选标记增权幅度，再用全部训练样本重拟合。

    仅实现加权核路径，不调用原版 R 包，也不启用伪 QTN 固定效应搜索。
    """
    n = len(y)
    m = n - max(1, n // 4)
    if m < 3 or type(top) is not int or top < 1 or not boosts:
        raise ValueError("加权核内层训练至少需要 3 头并提供有效权重网格")
    errors = {}
    for w in boosts:
        if number(w) < 0:
            raise ValueError("标记增权须非负")
        K = _weighted_kernel(Z[:n], y[:m], m, top, w)
        estimate, _ = blup(K, y[:m], cov[:m], penalty)
        errors[w] = float(np.mean((estimate[m:] - (y[m:] - y[:m].mean())) ** 2))
    best = min(errors, key=errors.get)
    K = _weighted_kernel(Z, y, n, top, best)
    return blup(K, y, cov, penalty)[0], {"boost": best, "validation_mse": errors}


def bayesian(model, Z, y, cov, seed, draws=200, burn=100, shrinkage=1.0, inclusion=0.05):
    """固定残差尺度的 Gibbs 采样，返回后验平均遗传分量和链前后半段均值差。

    BL 使用正态与指数混合表示拉普拉斯先验。BSLMM 在全标记小效应基础上叠加
    稀疏大效应，按两种方差的边际似然抽样指示变量。该实现使用固定超参数。
    """
    if (
        type(draws) is not int
        or draws < 2
        or type(burn) is not int
        or burn < 0
        or number(shrinkage) <= 0
        or not 0 < number(inclusion) < 1
    ):
        raise ValueError("抽样次数、先验或预热步数无效")
    n, p = len(y), Z.shape[1]
    rng = np.random.default_rng(seed)
    x = Z[:n]
    norms = (x * x).sum(0)
    scale = y.std()
    Y = (y - y.mean()) / scale
    beta = np.zeros(p)
    precision = np.ones(p) * shrinkage
    fixed = cov[:n]
    inv = np.linalg.inv(fixed.T @ fixed)
    chain = []
    residual = Y.copy()
    for step in range(burn + draws):
        b = rng.multivariate_normal(inv @ fixed.T @ (Y - x @ beta), inv)
        residual = Y - x @ beta - fixed @ b
        for j in range(p):
            residual += x[:, j] * beta[j]
            score = x[:, j] @ residual
            if model == "bslmm":
                # 两种正态分布的方差都包含多基因项，第二种另含稀疏效应方差。
                variances = np.array([1 / p, 1 / p + 1]) / shrinkage
                logs = -0.5 * np.log1p(norms[j] * variances) + 0.5 * score**2 / (
                    norms[j] + 1 / variances
                )
                odds = logs[1] - logs[0] + np.log(inclusion / (1 - inclusion))
                active = rng.random() < 1 / (1 + np.exp(-np.clip(odds, -500, 500)))
                precision[j] = 1 / variances[int(active)]
            var = 1 / (norms[j] + precision[j])
            beta[j] = rng.normal(score * var, np.sqrt(var))
            residual -= x[:, j] * beta[j]
        if model == "bayes_lasso":
            precision = rng.wald(shrinkage / np.maximum(np.abs(beta), 1e-8), shrinkage**2)
        if step >= burn:
            chain.append((Z @ beta) * scale)
    chain = np.array(chain)
    shift = np.abs(chain[: draws // 2].mean(0) - chain[draws // 2 :].mean(0)).max()
    return chain.mean(0), {"draws": draws, "burn": burn, "max_half_shift": float(shift)}


def neural(model, X, y, seed, device, epochs=40, hidden=16, lr=0.001, dropout=0.2, kernel=3):
    """在选定设备训练全连接 ANN 或三层一维卷积 DNNGP 本地实现，记录最终训练损失。

    DNNGP 采用卷积、批归一化、两次 dropout 和全连接输出。仅训练部分参与
    批归一化和参数更新，推断时关闭 dropout。返回的是标签预测值。
    """
    import torch
    from torch import nn

    if (
        type(epochs) is not int
        or epochs < 1
        or number(lr) <= 0
        or not 0 <= number(dropout) < 1
        or type(hidden) is not int
        or hidden < 1
        or type(kernel) is not int
        or kernel < 1
    ):
        raise ValueError("网络训练参数无效")
    with torch.random.fork_rng(devices=[torch.cuda.current_device()] if device == "cuda" else []):
        torch.manual_seed(seed)
        data = torch.as_tensor(X, dtype=torch.float32, device=device)
        labels = torch.tensor((y - y.mean()) / y.std(), dtype=torch.float32, device=device)
        layers = []
        width = X.shape[1]
        if model == "dnngp":
            data = data[:, None, :]
            for i in range(3):
                layers.extend(
                    [nn.Conv1d(1 if i == 0 else hidden, hidden, kernel, padding="same"), nn.ReLU()]
                )
            layers.extend([nn.BatchNorm1d(hidden), nn.Dropout(dropout), nn.Flatten()])
            width *= hidden
        net = nn.Sequential(
            *layers, nn.Linear(width, hidden), nn.ReLU(), nn.Dropout(dropout), nn.Linear(hidden, 1)
        )
        net.to(device)
        optimizer = torch.optim.Adam(net.parameters(), lr=lr)
        for _ in range(epochs):
            optimizer.zero_grad()
            loss = nn.functional.mse_loss(net(data[: len(y)]).flatten(), labels)
            loss.backward()
            optimizer.step()
        net.eval()
        with torch.no_grad():
            prediction = net(data).flatten().cpu().numpy() * y.std() + y.mean()
        return prediction, {
            "torch": str(torch.__version__),
            "epochs": epochs,
            "loss": float(loss.detach()),
        }


def regress(model, X, y, seed, options, device=None):
    """统一模型设备入口。每次尝试重新构建模型，避免复用发生显存错误的训练状态。"""
    if {
        "device",
        "device_type",
        "gpu_device_id",
        "gpu_platform_id",
        "n_jobs",
        "random_state",
        "nthread",
    } & options.keys():
        raise ValueError("设备、线程和随机种子由运行方案统一管理")

    def train(target):
        """将设备和拟合数据绑定到同一次尝试，返回主机数组及后端版本。"""
        return _regression_backend(model, X, y, seed, options, target)

    # 非 PyTorch 后端自行管理 CUDA 运行库，无需额外加载神经网络模型依赖。
    available = None if model in ("ann", "dnngp") else driver_available
    return accelerated(train, device, available=available)


def _regression_backend(model, X, y, seed, options, device):
    """在指定后端拟合回归器。cuML 缺失时允许回退到同类 scikit-learn 模型。"""
    import json
    from importlib.metadata import version

    if model in ("ann", "dnngp"):
        return neural(model, X, y, seed, device, **options)
    gpu = device == "cuda"
    if gpu and model in ("svr", "random_forest"):
        try:
            import cuml
            from cuml.ensemble import RandomForestRegressor as GpuForest
            from cuml.svm import SVR as GpuSVR
        except (ImportError, OSError) as exc:
            raise AcceleratorUnavailable("缺少可用的 cuML GPU 回归器") from exc
        solver = (
            GpuSVR(output_type="numpy")
            if model == "svr"
            else GpuForest(output_type="numpy", random_state=seed, n_streams=1)
        )
        if (
            options.keys() - solver.get_params().keys()
            or {"output_type", "n_streams", "handle"} & options.keys()
        ):
            raise AcceleratorUnavailable("cuML 不支持指定的回归参数")
        solver.set_params(**options)
        solver.fit(X[: len(y)], y)
        return np.asarray(solver.predict(X)).reshape(-1), {"cuml": cuml.__version__}
    package = "scikit-learn"
    if model == "svr":
        from sklearn.svm import SVR

        solver = SVR()
    elif model == "random_forest":
        from sklearn.ensemble import RandomForestRegressor

        solver = RandomForestRegressor(random_state=seed, n_jobs=1)
    elif model == "xgboost":
        from xgboost import DMatrix, XGBRegressor
        from xgboost.core import XGBoostError

        package = "xgboost"
        solver = XGBRegressor(random_state=seed, n_jobs=1, device=device)
    elif model == "lightgbm":
        from lightgbm import LGBMRegressor
        from lightgbm.basic import LightGBMError

        package = "lightgbm"
        solver = LGBMRegressor(
            random_state=seed, n_jobs=1, verbosity=-1, device_type="gpu" if gpu else "cpu"
        )
    else:
        raise ValueError("未登记的回归器")
    if options.keys() - solver.get_params().keys() or {"random_state", "n_jobs"} & options.keys():
        raise ValueError("超参数名称有误或试图覆盖运行配置")
    solver.set_params(**options)
    if model == "lightgbm":
        try:
            solver.fit(X[: len(y)], y)
        except LightGBMError as exc:
            # LightGBM 自定义异常并非 RuntimeError。由统一设备入口判断是否属设备故障。
            raise RuntimeError(str(exc)) from exc
    elif model == "xgboost":
        try:
            solver.fit(X[: len(y)], y)
            if gpu:
                # 驱动不可用时 XGBoost 可能只发出警告，训练完成后核实真实配置。
                booster = solver.get_booster()
                config = json.loads(booster.save_config())
                if not config["learner"]["generic_param"]["device"].startswith("cuda"):
                    raise AcceleratorUnavailable("XGBoost 未启用 CUDA")
                # 主机数组先封装为 DMatrix，避免直接调用 inplace_predict 时设备不一致。
                return booster.predict(DMatrix(X, nthread=1)), {package: version(package)}
        except XGBoostError as exc:
            # 按错误内容决定是否切换设备，参数错误不会重试。
            raise RuntimeError(str(exc)) from exc
    else:
        solver.fit(X[: len(y)], y)
    return solver.predict(X), {package: version(package)}
