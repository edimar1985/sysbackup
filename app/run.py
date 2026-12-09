import sys
import os
sys.path.insert(0, os.path.abspath('.'))

from app import create_app, db
from app.celery_app import make_celery

app = create_app()
celery = make_celery(app)

# No Windows sem Celery worker dedicado em background, executa tarefas de forma resiliente
celery.conf.update(
    task_always_eager=True,
    task_eager_propagates=True
)

if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else 5001
    print(f"Iniciando SysBkpManager na porta {port}...")
    app.run(host='0.0.0.0', port=port, debug=False)
