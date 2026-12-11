"""可观测性辅助模块：提供请求级 request_id 上下文变量与统一日志配置。"""

import logging
from contextvars import ContextVar
from logging.handlers import RotatingFileHandler

from app.config import settings


# 用 ContextVar 而非全局变量保存请求编号，异步并发下各请求互不串号
request_id = ContextVar("request_id", default="-")


class RequestLogFilter(logging.Filter):
    """日志过滤器：把当前上下文的 request_id 注入每条日志记录，供格式化模板输出。"""

    def filter(self, record: logging.LogRecord) -> bool:
        """为日志记录挂上 request_id 属性；始终返回 True 表示不过滤任何日志。"""
        record.request_id = request_id.get()
        return True


def configure_logging() -> None:
    """初始化 app 命名空间日志：同时输出到控制台与按大小滚动的文件，并绑定 request_id。

    重复调用时直接返回，避免热重载或测试中重复挂载 handler 造成日志翻倍。
    """
    logger = logging.getLogger("app")
    # 已配置过则不再重复添加 handler，否则同一条日志会被打印多次
    if logger.handlers:
        return

    directory = settings.STORAGE_ROOT / "logs"
    directory.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s request_id=%(request_id)s %(message)s"
    )
    handlers = (
        logging.StreamHandler(),
        # 单文件 5MB、保留 4 个备份，防止长期运行把磁盘写满
        RotatingFileHandler(
            directory / "backend.log", maxBytes=5 * 1024 * 1024, backupCount=4, encoding="utf-8"
        ),
    )
    for handler in handlers:
        handler.setFormatter(formatter)
        handler.addFilter(RequestLogFilter())
        logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    # 关闭向 root logger 传播，避免被第三方库的 root 配置重复输出
    logger.propagate = False


def close_logging() -> None:
    """关闭并移除 app 命名空间下所有 handler，供应用退出时释放日志文件句柄。"""
    logger = logging.getLogger("app")
    # 遍历副本再删除，避免边迭代边修改 handlers 列表
    for handler in logger.handlers[:]:
        logger.removeHandler(handler)
        handler.close()
