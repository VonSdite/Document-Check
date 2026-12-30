from collections import OrderedDict
from pathlib import Path
from threading import Lock
from typing import Callable, TypeVar
from weakref import WeakValueDictionary

T = TypeVar("T")
_MAX_CACHE_ENTRIES = 16
_cache_lock = Lock()
_load_locks = WeakValueDictionary()
_LOAD_TIMEOUT_SECONDS = 30

_cache: OrderedDict[
    tuple[str, str], tuple[tuple[int, int, int], tuple[object, ...]]
] = OrderedDict()


def load_cached_terms(
    namespace: str, path: Path, loader: Callable[[Path], list[T]]
) -> list[T]:
    resolved_path = Path(path).resolve()
    cache_key = (str(namespace), str(resolved_path))
    with _cache_lock:
        load_lock = _load_locks.setdefault(cache_key, Lock())
    if not load_lock.acquire(timeout=_LOAD_TIMEOUT_SECONDS):
        raise TimeoutError("等待词库读取超时，请稍后重试。")
    try:
        signature = _file_signature(resolved_path)
        with _cache_lock:
            cached = _cache.get(cache_key)
            if cached is not None and cached[0] == signature:
                _cache.move_to_end(cache_key)
            else:
                cached = None
        if cached is not None:
            return list(cached[1])

        for _ in range(2):
            values = tuple(loader(resolved_path))
            after = _file_signature(resolved_path)
            if signature == after:
                break
            signature = after
        else:
            raise OSError("词库文件正在更新，请稍后重试。")
        with _cache_lock:
            # 清空缓存后，正在读取旧版本的线程只向自己的调用方返回结果。
            if _load_locks.get(cache_key) is load_lock:
                _cache[cache_key] = (signature, values)
                _cache.move_to_end(cache_key)
                while len(_cache) > _MAX_CACHE_ENTRIES:
                    _cache.popitem(last=False)
        return list(values)
    finally:
        load_lock.release()


def clear_term_file_cache():
    with _cache_lock:
        _cache.clear()
        _load_locks.clear()


def _file_signature(path: Path) -> tuple[int, int, int]:
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size
