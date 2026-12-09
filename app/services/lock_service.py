import os
import logging
import threading

logger = logging.getLogger(__name__)

_redis_client = None
_local_locks = {}
_local_locks_lock = threading.Lock()

def get_redis_client():
    """Retorna cliente de conexão Redis reutilizável para locks e barramento."""
    global _redis_client
    if _redis_client is not None:
        return _redis_client
    
    redis_url = os.environ.get('REDIS_URL') or os.environ.get('CELERY_BROKER_URL') or 'redis://localhost:6379/0'
    try:
        import redis
        client = redis.Redis.from_url(redis_url, socket_connect_timeout=3, socket_timeout=3)
        client.ping()
        _redis_client = client
        return _redis_client
    except Exception as e:
        logger.warning(f"Não foi possível conectar ao Redis ({e}). Utilizando fallback de locks locais em memória.")
        return None

class LocalMemoryLock:
    def __init__(self, key):
        self.key = key
        with _local_locks_lock:
            if key not in _local_locks:
                _local_locks[key] = threading.Lock()
            self._lock = _local_locks[key]

    def acquire(self, blocking=False):
        return self._lock.acquire(blocking=blocking)

    def release(self):
        try:
            self._lock.release()
        except RuntimeError:
            pass

def acquire_task_lock(lock_key, timeout=7200):
    """
    Tenta adquirir um lock não-bloqueante distribuído via Redis.
    Retorna o objeto lock se adquirido com sucesso, ou None se já estiver travado.
    """
    client = get_redis_client()
    if client:
        try:
            lock = client.lock(f"sysbkpmanager:{lock_key}", timeout=timeout)
            acquired = lock.acquire(blocking=False)
            if acquired:
                return lock
            return None
        except Exception as e:
            logger.warning(f"Erro ao adquirir lock no Redis ({e}). Utilizando fallback em memória.")
    
    lock = LocalMemoryLock(lock_key)
    if lock.acquire(blocking=False):
        return lock
    return None

def release_task_lock(lock_obj):
    """Libera a trava de forma segura sem lançar exceções não tratadas."""
    if lock_obj:
        try:
            lock_obj.release()
        except Exception as e:
            logger.warning(f"Aviso ao liberar lock: {e}")

def release_task_lock_by_key(lock_key):
    """Força a exclusão de uma trava no Redis ou memória pela chave."""
    client = get_redis_client()
    if client:
        try:
            client.delete(f"sysbkpmanager:{lock_key}")
            client.delete(f"sysbkpmanager:{lock_key}:lock")
        except Exception as e:
            logger.warning(f"Erro ao forçar liberação de chave no Redis ({e})")
    
    with _local_locks_lock:
        if lock_key in _local_locks:
            try:
                _local_locks[lock_key].release()
            except RuntimeError:
                pass
            del _local_locks[lock_key]

def clear_all_task_locks():
    """Limpa todas as travas ativas no Redis e memória local."""
    count = 0
    client = get_redis_client()
    if client:
        try:
            keys = client.keys("sysbkpmanager:backup:*")
            if keys:
                count = client.delete(*keys)
        except Exception as e:
            logger.warning(f"Erro ao limpar todas as travas no Redis ({e})")
    
    with _local_locks_lock:
        _local_locks.clear()
    
    return count
