"""
Rotas de manutenção e patches de schema do banco de dados.

Inclui:
- Patches de schema (fix_*_schema): adicionam colunas via ALTER TABLE
- Escalonamento de containers Docker (/api/container_scale)
"""
import os
import subprocess

from flask import jsonify, request
from flask_login import login_required, current_user
from sqlalchemy import text

from app.models import db
from . import bp
from app.routes import admin_required


# ---------------------------------------------------------------------------
# Patches de Schema (rotas de utilidade de migração de banco de dados)
# ---------------------------------------------------------------------------

@bp.route('/fix_smart_schedule_schema')
def fix_smart_schedule_schema():
    """Rota de utilidade para aplicar as colunas de Smart Schedule faltantes no banco de dados."""
    try:
        with db.engine.connect() as conn:
            conn.execute(text("ALTER TABLE schedules ADD COLUMN IF NOT EXISTS full_backup_day INTEGER"))
            conn.execute(text("ALTER TABLE schedules ADD COLUMN IF NOT EXISTS log_backup_interval_minutes INTEGER"))
            conn.commit()
        return "Schema atualizado com sucesso! Colunas Smart Schedule adicionadas. <a href='/'>Voltar ao Início</a>"
    except Exception as e:
        return f"Erro ao atualizar schema: {str(e)}"


@bp.route('/fix_gfs_schema')
def fix_gfs_schema():
    """Rota de utilidade para aplicar as colunas GFS faltantes no banco de dados."""
    try:
        with db.engine.connect() as conn:
            commands = [
                "ALTER TABLE schedules ADD COLUMN IF NOT EXISTS keep_daily INTEGER DEFAULT 7",
                "ALTER TABLE schedules ADD COLUMN IF NOT EXISTS keep_weekly INTEGER DEFAULT 4",
                "ALTER TABLE schedules ADD COLUMN IF NOT EXISTS keep_monthly INTEGER DEFAULT 12",
                "ALTER TABLE schedules ADD COLUMN IF NOT EXISTS keep_yearly INTEGER DEFAULT 0"
            ]
            for cmd in commands:
                conn.execute(text(cmd))
            conn.commit()
        return "Schema atualizado com sucesso! As colunas GFS foram adicionadas. <a href='/'>Voltar ao Início</a>"
    except Exception as e:
        return f"Erro ao atualizar schema: {str(e)}"


@bp.route('/fix_migration_schema')
def fix_migration_schema():
    """Rota de utilidade para adicionar a coluna 'schemas' na tabela 'migrations'."""
    try:
        with db.engine.connect() as conn:
            conn.execute(text("ALTER TABLE migrations ADD COLUMN IF NOT EXISTS schemas TEXT"))
            conn.commit()
        return "Schema atualizado com sucesso! Coluna 'schemas' adicionada em 'migrations'. <a href='/'>Voltar ao Início</a>"
    except Exception as e:
        return f"Erro ao atualizar schema: {str(e)}"


@bp.route('/fix_ai_analysis_schema')
@login_required
@admin_required
def fix_ai_analysis_schema():
    """Adiciona coluna de persistência de análise IA nas tabelas de tarefas."""
    try:
        with db.engine.connect() as conn:
            for table in ['backups', 'restores', 'migrations', 'sandbox_tests']:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS ai_analysis TEXT"))
            conn.commit()
        return "Schema de IA atualizado! Coluna 'ai_analysis' adicionada. <a href='/'>Voltar</a>"
    except Exception as e:
        return f"Erro: {str(e)}"


# ---------------------------------------------------------------------------
# Escalonamento de Containers
# ---------------------------------------------------------------------------

@bp.route('/api/container_scale', methods=['POST'])
@login_required
def container_scale():
    """Ajusta a escala de um container Docker (apenas administradores)."""
    if not current_user.is_administrator:
        return jsonify({'status': 'error', 'message': 'Acesso negado.'}), 403

    data = request.get_json(silent=True) or {}
    container_name = (data.get('container_name') or '').strip()
    action = (data.get('action') or '').strip().lower()

    if not container_name or action not in {'up', 'down'}:
        return jsonify({'status': 'error', 'message': 'Parâmetros inválidos.'}), 400

    try:
        compose_file = None
        for candidate in ['docker-compose.yml', 'docker-compose.yaml', 'compose.yaml', 'compose.yml']:
            if os.path.exists(candidate):
                compose_file = candidate
                break

        if compose_file:
            delta = 1 if action == 'up' else -1
            subprocess.run(
                ['docker', 'compose', '-f', compose_file, 'up', '-d', '--scale',
                 f'{container_name}={max(1, 1 + delta)}'],
                check=True,
                capture_output=True,
                text=True,
                timeout=120,
            )
            return jsonify({'status': 'success', 'message': f'Escala aplicada para {container_name}.'})

        subprocess.run(
            ['docker', 'service', 'scale', f'{container_name}=1'],
            check=True, capture_output=True, text=True, timeout=120
        )
        return jsonify({'status': 'success', 'message': f'Escala aplicada para {container_name}.'})

    except subprocess.CalledProcessError as exc:
        return jsonify({
            'status': 'error',
            'message': exc.stderr.strip() or exc.stdout.strip() or 'Falha ao ajustar escala.'
        }), 500
    except Exception as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 500
