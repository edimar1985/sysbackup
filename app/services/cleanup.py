import os
import shutil
import time
from datetime import datetime as dt, timedelta
from app.models import db, Backup, Log, Migration, Schedule
from app.config_utils import get_config as get_config_service
from app.utils import set_linux_immutability, get_local_datetime

def _parse_date_folder(folder_name):
    """
    Retorna datetime.date se folder_name for uma pasta de data válida (YYYYMMDD, YYYY-MM-DD ou YYYY_MM_DD).
    Caso contrário, retorna None.
    """
    if not folder_name or not isinstance(folder_name, str):
        return None
    for fmt in ('%Y%m%d', '%Y-%m-%d', '%Y_%m_%d'):
        try:
            parsed = dt.strptime(folder_name, fmt).date()
            if 2000 <= parsed.year <= 2100:
                return parsed
        except (ValueError, TypeError):
            continue
    return None

def _is_dir_empty_or_only_empty_dirs(dir_path):
    """
    Verifica se um diretório está totalmente vazio ou contém apenas subdiretórios vazios.
    """
    try:
        if not os.path.isdir(dir_path):
            return False
        for root, dirs, files in os.walk(dir_path):
            if files:
                return False
        return True
    except Exception:
        return False

def _safe_remove_dir(dir_path):
    """
    Remove recursivamente uma pasta e todo seu conteúdo com segurança,
    destravando atributos de imutabilidade (Linux/Windows) antes da exclusão.
    """
    try:
        if not os.path.exists(dir_path):
            return True
        set_linux_immutability(dir_path, immutable=False)
        shutil.rmtree(dir_path, ignore_errors=True)
        return not os.path.exists(dir_path)
    except Exception as e:
        print(f"Aviso ao remover pasta {dir_path}: {e}")
        return False

def _normalize_path(p):
    """Normaliza o caminho para comparação consistente entre sistemas operacionais."""
    if not p:
        return ""
    return os.path.abspath(p).replace('\\', '/').rstrip('/')

def _has_active_backups_in_dir(target_dir):
    """
    Verifica se existe algum backup registrado no banco cujo destino esteja
    contido dentro de target_dir ou seja igual a target_dir.
    """
    if not target_dir:
        return False

    target_clean = _normalize_path(target_dir)
    folder_name = os.path.basename(target_clean)
    base_backup_dir = get_config_service('local_backup_path', '/app/backups')
    base_clean = _normalize_path(base_backup_dir)

    # Busca candidatos que contenham o nome da pasta no destination_path
    candidates = Backup.query.filter(
        Backup.destination_path.ilike(f"%{folder_name}%")
    ).all()

    for b in candidates:
        if not b.destination_path:
            continue
        b_dest = b.destination_path
        if not os.path.isabs(b_dest):
            b_dest = os.path.join(base_clean, b_dest)
        b_clean = _normalize_path(b_dest)
        if b_clean == target_clean or b_clean.startswith(target_clean + '/'):
            return True

    return False

def _find_date_dir_in_path(path):
    """
    Se 'path' ou algum de seus diretórios pais for uma pasta de data (YYYYMMDD, etc.),
    retorna (caminho_absoluto_da_pasta_de_data, data_objeto).
    Caso contrário, retorna (None, None).
    """
    if not path:
        return None, None
    curr = os.path.abspath(path)
    for _ in range(5):
        base = os.path.basename(curr)
        p_date = _parse_date_folder(base)
        if p_date:
            return curr, p_date
        parent = os.path.dirname(curr)
        if parent == curr:
            break
        curr = parent
    return None, None

def cleanup_expired_date_folders(schedule_id=None, retention_days=None):
    """
    Varre os diretórios de backup procurando pastas de datas que já expiraram a retenção
    e que não possuem mais nenhum backup ativo no banco de dados, removendo-as completamente
    para evitar acúmulo de pastas vazias ou resíduos/lixo.
    """
    base_backup_dir = get_config_service('local_backup_path', '/app/backups')
    if not os.path.exists(base_backup_dir):
        return 0

    today = get_local_datetime(dt.utcnow()).date()
    removed_folders_count = 0

    # Determina corte de retenção
    if retention_days and retention_days > 0:
        global_cutoff = today - timedelta(days=retention_days)
    else:
        all_schedules = Schedule.query.filter(Schedule.retention_days.isnot(None), Schedule.retention_days > 0).all()
        if all_schedules:
            min_ret = min(s.retention_days for s in all_schedules)
            global_cutoff = today - timedelta(days=min_ret)
        else:
            global_cutoff = today - timedelta(days=7)

    # Identifica raízes a verificar: base_backup_dir e pastas de ambiente (PRD, DEV, etc)
    roots_to_check = [base_backup_dir]
    try:
        for entry in os.listdir(base_backup_dir):
            entry_path = os.path.join(base_backup_dir, entry)
            if os.path.isdir(entry_path) and not _parse_date_folder(entry):
                if entry not in ['migration_temp', 'restic_repo', 'temp_explorer', 'temp_restores', 'physical_cache', 'wal', 'instance', 'temp', 'logs']:
                    roots_to_check.append(entry_path)
    except Exception as e:
        print(f"Aviso ao listar raízes de backup em {base_backup_dir}: {e}")

    for root in roots_to_check:
        try:
            entries = os.listdir(root)
        except Exception:
            continue

        for item in entries:
            folder_path = os.path.join(root, item)
            if not os.path.isdir(folder_path):
                continue

            folder_date = _parse_date_folder(item)
            if not folder_date:
                continue

            # Invariante Sagrada: Nunca apagar pastas de hoje ou do futuro
            if folder_date >= today:
                continue

            # 1. Se a pasta inteira da data não possui nenhum backup ativo no banco
            if not _has_active_backups_in_dir(folder_path):
                # Se estiver vazia OU se a data já expirou a retenção
                if _is_dir_empty_or_only_empty_dirs(folder_path) or folder_date < global_cutoff:
                    if _safe_remove_dir(folder_path):
                        removed_folders_count += 1
                        print(f"Limpeza de Retenção: Pasta completa da data expirada removida: {folder_path}")
                        continue

            # 2. Se a pasta da data ainda tem backups ativos de algum agendamento,
            # verifica se subpastas de outros agendamentos dentro dela expiraram
            try:
                sub_entries = os.listdir(folder_path)
            except Exception:
                continue

            for sub_item in sub_entries:
                sub_path = os.path.join(folder_path, sub_item)
                if not os.path.isdir(sub_path):
                    continue

                if not _has_active_backups_in_dir(sub_path):
                    is_empty = _is_dir_empty_or_only_empty_dirs(sub_path)
                    if is_empty or folder_date < global_cutoff:
                        if _safe_remove_dir(sub_path):
                            removed_folders_count += 1
                            print(f"Limpeza de Retenção: Subpasta expirada removida: {sub_path}")

            # Após limpar subpastas, se a pasta da data ficou completamente vazia, remove a pasta da data
            if _is_dir_empty_or_only_empty_dirs(folder_path) and not _has_active_backups_in_dir(folder_path):
                if _safe_remove_dir(folder_path):
                    removed_folders_count += 1
                    print(f"Limpeza de Retenção: Pasta de data que ficou vazia removida: {folder_path}")

    return removed_folders_count

def _delete_single_backup(backup):
    """
    Remove fisicamente os arquivos locais, o arquivo na nuvem e o registro no banco de dados,
    incluindo todas as dependências em tabelas filhas (SandboxTest, Restore, BackupDetail).
    """
    from app.cloud_service import delete_backup_from_cloud
    from app.models import Restore, SandboxTest, BackupDetail

    # Garante que a sessão não está em estado corrompido de iterações anteriores
    db.session.rollback()

    # 1. Remove da Nuvem (não interrompe o fluxo se falhar)
    try:
        delete_backup_from_cloud(backup)
    except Exception as cloud_err:
        print(f"Aviso: Erro ao deletar backup {backup.id} da nuvem: {cloud_err}")

    # 2. Remove Arquivos Locais no Disco
    base_backup_dir = get_config_service('local_backup_path', '/app/backups')

    candidate_dirs = set()
    if backup.destination_path:
        candidate_dirs.add(backup.destination_path)
        if not os.path.isabs(backup.destination_path):
            candidate_dirs.add(os.path.join(base_backup_dir, backup.destination_path))

    server_env = getattr(backup.server, 'environment', 'PRD') if backup.server else 'PRD'
    candidate_dirs.add(os.path.join(base_backup_dir, server_env))
    candidate_dirs.add(base_backup_dir)

    # Identifica extensões e arquivos complementares (.zip, .enc, .log, etc)
    filenames_to_check = set()
    if backup.filename:
        filenames_to_check.add(backup.filename)
        base_name = os.path.splitext(backup.filename)[0]
        base_no_ext = os.path.splitext(base_name)[0]
        for b_name in [base_name, base_no_ext]:
            filenames_to_check.add(f"{b_name}.zip")
            filenames_to_check.add(f"{b_name}.zip.enc")
            filenames_to_check.add(f"{b_name}.enc")
            filenames_to_check.add(f"{b_name}.tar.zst")
            filenames_to_check.add(f"{b_name}.tar")
            filenames_to_check.add(f"{b_name}.bak")
            filenames_to_check.add(f"{b_name}.dump")
            filenames_to_check.add(f"{b_name}.log")

    if backup.log_file:
        filenames_to_check.add(backup.log_file)

    for c_dir in candidate_dirs:
        if not c_dir or not os.path.exists(c_dir):
            continue

        for fname in filenames_to_check:
            full_path = os.path.join(c_dir, fname)
            if os.path.exists(full_path):
                try:
                    set_linux_immutability(full_path, immutable=False)
                    if os.path.isdir(full_path):
                        shutil.rmtree(full_path)
                    else:
                        os.remove(full_path)
                except Exception as file_err:
                    print(f"Aviso ao remover arquivo local {full_path}: {file_err}")

    # Salva referências para limpeza de pastas vazias/expiradas pós-commit
    backup_dest = backup.destination_path
    backup_id = backup.id

    # 3. Remove do Banco: apaga registros filhos antes do pai para evitar ForeignKeyViolation
    try:
        SandboxTest.query.filter_by(backup_id=backup.id).delete(synchronize_session=False)
    except Exception:
        pass

    try:
        Restore.query.filter_by(backup_id=backup.id).update({'backup_id': None}, synchronize_session=False)
    except Exception:
        pass

    try:
        Backup.query.filter_by(parent_backup_id=backup.id).update({'parent_backup_id': None}, synchronize_session=False)
    except Exception:
        pass

    try:
        BackupDetail.query.filter_by(backup_id=backup.id).delete(synchronize_session=False)
    except Exception:
        pass

    db.session.delete(backup)
    db.session.commit()

    # 4. Remove a pasta do backup se ficou vazia, e remove a pasta completa da data se todos os backups expiraram
    try:
        if backup_dest:
            base_backup_dir = get_config_service('local_backup_path', '/app/backups')
            abs_dest = backup_dest if os.path.isabs(backup_dest) else os.path.join(base_backup_dir, backup_dest)
            abs_dest = os.path.abspath(abs_dest)

            # Verifica se outro backup ainda aponta para este diretório exato
            still_used = Backup.query.filter(Backup.destination_path == backup_dest).first()
            if not still_used and os.path.exists(abs_dest) and os.path.isdir(abs_dest):
                if _is_dir_empty_or_only_empty_dirs(abs_dest):
                    _safe_remove_dir(abs_dest)

            # Localiza a pasta de data ancestral no caminho (se houver)
            date_dir, parsed_date = _find_date_dir_in_path(abs_dest)
            if date_dir and parsed_date and os.path.exists(date_dir):
                today = get_local_datetime(dt.utcnow()).date()
                if parsed_date < today:
                    # Se não restou nenhum backup ativo no banco dentro desta pasta de data
                    if not _has_active_backups_in_dir(date_dir):
                        _safe_remove_dir(date_dir)
                        print(f"Limpeza de Retenção: Pasta completa da data expirada removida: {date_dir}")
    except Exception as cleanup_dir_err:
        print(f"Aviso ao limpar pasta da data expirada do backup {backup_id}: {cleanup_dir_err}")

def cleanup_old_backups(schedule_id):
    """
    Remove backups antigos baseados na política de retenção configurada para o agendamento.
    
    Regras de Governança e Segurança:
    1. Respeita 'schedule.retention_days' como limite de retenção configurado pelo usuário no painel.
    2. Suporta GFS para agendamentos Smart ('smart_sql_server') ou quando retenção em dias não estiver definida.
    3. INVARIANTE SAGRADA (Chesterton's Fence / AGENTS.md):
       NUNCA exclui um backup FULL base se houver algum backup diferencial (DIFF),
       incremental (INCR) ou WAL ativo que dependa dele.
    4. INVARIANTE DE SEGURANÇA:
       NUNCA deixa o agendamento com 0 backups bem-sucedidos. O backup de sucesso mais recente
       é SEMPRE preservado.
    5. IMUTABILIDADE:
       Backups protegidos por período de imutabilidade ('immutable_days') NUNCA são excluídos.
    """
    deleted_count = 0
    try:
        schedule = Schedule.query.get(schedule_id)
        if not schedule:
            return 0

        # Busca todos os backups ordenados do mais recente para o mais antigo
        all_backups = Backup.query.filter(
            Backup.schedule_id == schedule.id
        ).order_by(Backup.created_at.desc()).all()

        if not all_backups:
            return 0

        success_backups = [b for b in all_backups if b.status == 'Success']
        now_utc = dt.utcnow()
        keep_ids = set()

        # --- REGRA 1: Sempre preservar pelo menos o backup mais recente com sucesso ---
        if success_backups:
            keep_ids.add(success_backups[0].id)

        # --- REGRA 2: Determinação dos backups a manter com base na Retenção ---
        retention_days = schedule.retention_days

        if schedule.backup_type == 'smart_sql_server':
            # Modo Smart SQL Server: aplica política GFS respeitando retenção máxima se configurada
            keep_daily = schedule.keep_daily if schedule.keep_daily is not None else 7
            keep_weekly = schedule.keep_weekly if schedule.keep_weekly is not None else 4
            keep_monthly = schedule.keep_monthly if schedule.keep_monthly is not None else 12
            keep_yearly = schedule.keep_yearly if schedule.keep_yearly is not None else 0

            seen_days = set()
            seen_weeks = set()
            seen_months = set()
            seen_years = set()

            retention_cutoff = now_utc - timedelta(days=retention_days) if retention_days and retention_days > 0 else None

            for backup in success_backups:
                if retention_cutoff and backup.created_at < retention_cutoff:
                    continue

                b_date = backup.created_at.date()
                b_year, b_week, _ = b_date.isocalendar()
                b_month = (b_date.year, b_date.month)
                b_year_key = b_date.year

                should_keep = False
                if len(seen_days) < keep_daily:
                    seen_days.add(b_date)
                    should_keep = True
                elif len(seen_weeks) < keep_weekly and (b_year, b_week) not in seen_weeks:
                    seen_weeks.add((b_year, b_week))
                    should_keep = True
                elif len(seen_months) < keep_monthly and b_month not in seen_months:
                    seen_months.add(b_month)
                    should_keep = True
                elif len(seen_years) < keep_yearly and b_year_key not in seen_years:
                    seen_years.add(b_year_key)
                    should_keep = True

                if should_keep:
                    keep_ids.add(backup.id)

        elif retention_days and retention_days > 0:
            # Modo Padrão com retenção em dias configurada pelo usuário:
            # Mantém todos os backups dentro do período de retenção
            retention_cutoff = now_utc - timedelta(days=retention_days)
            for backup in success_backups:
                if backup.created_at >= retention_cutoff:
                    keep_ids.add(backup.id)

        else:
            # Fallback seguro caso retention_days não esteja definido:
            # Mantém janela básica sem estourar períodos infinitos
            keep_daily = schedule.keep_daily if schedule.keep_daily is not None else 7
            keep_weekly = schedule.keep_weekly if schedule.keep_weekly is not None else 4
            keep_monthly = schedule.keep_monthly if schedule.keep_monthly is not None else 0
            keep_yearly = schedule.keep_yearly if schedule.keep_yearly is not None else 0

            seen_days = set()
            seen_weeks = set()
            seen_months = set()
            seen_years = set()

            for backup in success_backups:
                b_date = backup.created_at.date()
                b_year, b_week, _ = b_date.isocalendar()
                b_month = (b_date.year, b_date.month)
                b_year_key = b_date.year

                should_keep = False
                if len(seen_days) < keep_daily:
                    seen_days.add(b_date)
                    should_keep = True
                elif len(seen_weeks) < keep_weekly and (b_year, b_week) not in seen_weeks:
                    seen_weeks.add((b_year, b_week))
                    should_keep = True
                elif len(seen_months) < keep_monthly and b_month not in seen_months:
                    seen_months.add(b_month)
                    should_keep = True
                elif len(seen_years) < keep_yearly and b_year_key not in seen_years:
                    seen_years.add(b_year_key)
                    should_keep = True

                if should_keep:
                    keep_ids.add(backup.id)

        # --- REGRA 3: INVARIANTE SAGRADA DE DEPENDÊNCIA (AGENTS.md Invariante 2.B.3) ---
        # Se um backup FULL for candidato à exclusão, mas qualquer backup filho
        # (DIFF, INCR ou WAL) mantido em keep_ids depender dele, PRESERVA O PAI!
        active_kept_backups = [b for b in success_backups if b.id in keep_ids]

        for active_child in active_kept_backups:
            if active_child.parent_backup_id:
                keep_ids.add(active_child.parent_backup_id)

            if active_child.mode in ['physical', 'wal'] or (active_child.backup_type in ['diff', 'incr']):
                prior_full = Backup.query.filter(
                    Backup.server_id == active_child.server_id,
                    Backup.mode == 'physical',
                    Backup.backup_type == 'full',
                    Backup.status == 'Success',
                    Backup.created_at <= active_child.created_at
                ).order_by(Backup.created_at.desc()).first()
                if prior_full:
                    keep_ids.add(prior_full.id)

        # --- REGRA 4: Imutabilidade (immutable_days) ---
        if schedule.immutable_days and schedule.immutable_days > 0:
            immutable_cutoff = now_utc - timedelta(days=schedule.immutable_days)
            for b in all_backups:
                if b.created_at >= immutable_cutoff:
                    keep_ids.add(b.id)

        # --- REGRA 5: Identificar backups para exclusão ---
        failed_cutoff = now_utc - timedelta(days=7)
        if retention_days and retention_days < 7:
            failed_cutoff = now_utc - timedelta(days=retention_days)

        backups_to_delete = []
        for b in all_backups:
            if b.id in keep_ids:
                continue
            if b.status == 'Success':
                backups_to_delete.append(b)
            elif b.status in ['Failed', 'Cancelled'] and b.created_at < failed_cutoff:
                backups_to_delete.append(b)

        # Executa a exclusão de cada backup
        for backup in backups_to_delete:
            try:
                _delete_single_backup(backup)
                deleted_count += 1
            except Exception as e:
                db.session.rollback()
                print(f"Erro ao limpar backup {backup.id} ({backup.filename}): {e}")

        # Varre e remove pastas de datas expiradas ou que ficaram vazias para este agendamento
        try:
            cleanup_expired_date_folders(schedule_id=schedule.id, retention_days=retention_days)
        except Exception as fold_err:
            print(f"Aviso ao limpar pastas de datas expiradas para agendamento {schedule_id}: {fold_err}")

    except Exception as e:
        db.session.rollback()
        print(f"Erro na limpeza de backups antigos do agendamento {schedule_id}: {e}")

    return deleted_count

def cleanup_all_old_backups():
    """
    Executa a rotina de retenção para todos os agendamentos cadastrados no sistema.
    Também limpa backups órfãos/avulsos antigos (status Failed/Cancelled > 7 dias)
    e remove completamente pastas de datas que expiraram a retenção no disco.
    """
    total_deleted = 0
    try:
        schedules = Schedule.query.all()
        for schedule in schedules:
            try:
                deleted = cleanup_old_backups(schedule.id)
                total_deleted += deleted
            except Exception as sched_err:
                print(f"Erro ao executar retenção no agendamento {schedule.id} ({schedule.name}): {sched_err}")

        # Limpeza de backups avulsos (sem agendamento) antigos com falha
        try:
            failed_cutoff = dt.utcnow() - timedelta(days=7)
            orphan_failed = Backup.query.filter(
                Backup.schedule_id.is_(None),
                Backup.status.in_(['Failed', 'Cancelled']),
                Backup.created_at < failed_cutoff
            ).all()
            for b in orphan_failed:
                try:
                    _delete_single_backup(b)
                    total_deleted += 1
                except Exception:
                    pass
        except Exception as orphan_err:
            print(f"Erro ao limpar backups avulsos com falha: {orphan_err}")

        # Varredura global de pastas de datas que já expiraram a retenção
        try:
            cleanup_expired_date_folders()
        except Exception as global_fold_err:
            print(f"Aviso ao executar limpeza global de pastas de datas expiradas: {global_fold_err}")

    except Exception as e:
        print(f"Erro geral na rotina global de retenção: {e}")

    return total_deleted

def cleanup_system_temp_files(app):
    """Limpa arquivos temporários do sistema (uploads, restores, explorers)."""
    count = 0
    # Diretórios de Instância (temp, uploads, etc)
    instance_dirs = ['temp', 'temp_restores', 'temp_explorer', 'uploads', 'temp_restore_chain']
    
    for d_name in instance_dirs:
        d_path = os.path.join(app.instance_path, d_name)
        if os.path.exists(d_path):
            for item in os.listdir(d_path):
                item_path = os.path.join(d_path, item)
                try:
                    if os.path.isfile(item_path) or os.path.islink(item_path):
                        os.unlink(item_path)
                        count += 1
                    elif os.path.isdir(item_path):
                        shutil.rmtree(item_path)
                        count += 1
                except Exception as e:
                    print(f"Erro ao limpar {item_path}: {e}")

    # Diretórios de Backup (migration_temp, extract_*)
    base_backup_dir = get_config_service('local_backup_path', '/app/backups')
    
    # migration_temp
    mig_temp = os.path.join(base_backup_dir, 'migration_temp')
    if os.path.exists(mig_temp):
        for item in os.listdir(mig_temp):
            item_path = os.path.join(mig_temp, item)
            try:
                if os.path.isfile(item_path) or os.path.islink(item_path):
                    os.unlink(item_path)
                    count += 1
                elif os.path.isdir(item_path):
                    shutil.rmtree(item_path)
                    count += 1
            except Exception as e:
                print(f"Erro ao limpar {item_path}: {e}")

    # temp_explorer (Backups efêmeros)
    temp_explorer_dir = os.path.join(base_backup_dir, 'temp_explorer')
    if os.path.exists(temp_explorer_dir):
        for item in os.listdir(temp_explorer_dir):
            item_path = os.path.join(temp_explorer_dir, item)
            try:
                if os.path.isfile(item_path) or os.path.islink(item_path):
                    os.unlink(item_path)
                    count += 1
                elif os.path.isdir(item_path):
                    shutil.rmtree(item_path)
                    count += 1
            except Exception as e:
                print(f"Erro ao limpar {item_path}: {e}")

    # extract_* na raiz de backups (criados por restores antigos)
    if os.path.exists(base_backup_dir):
        for item in os.listdir(base_backup_dir):
            if item.startswith('extract_') and os.path.isdir(os.path.join(base_backup_dir, item)):
                try:
                    shutil.rmtree(os.path.join(base_backup_dir, item))
                    count += 1
                except Exception as e:
                    print(f"Erro ao limpar {item}: {e}")

    return count

def cleanup_temp_migration_files(max_age_hours=24):
    """
    Remove arquivos temporários de migração que excedem a idade máxima.
    """
    base_backup_dir = get_config_service('local_backup_path', '/app/backups')
    migration_temp_dir = os.path.join(base_backup_dir, "migration_temp")
    
    if not os.path.exists(migration_temp_dir):
        return 0

    deleted_count = 0
    cutoff_time = time.time() - (max_age_hours * 3600)

    try:
        for filename in os.listdir(migration_temp_dir):
            filepath = os.path.join(migration_temp_dir, filename)
            try:
                # Verifica data de modificação
                if os.path.getmtime(filepath) < cutoff_time:
                    if os.path.isfile(filepath) or os.path.islink(filepath):
                        os.remove(filepath)
                    elif os.path.isdir(filepath):
                        shutil.rmtree(filepath)
                    deleted_count += 1
            except Exception as e:
                print(f"Erro ao processar/remover {filename}: {e}")
    except Exception as e:
        print(f"Erro ao limpar diretório de migração: {e}")
    
    return deleted_count

def cleanup_old_migrations(app):
    """
    Remove registros de migração antigos, seus logs físicos e registros da tabela Log
    que excedem a quantidade de dias de retenção configurada.
    """
    with app.app_context():
        # Obtém a retenção em dias (padrão 30 dias se não configurado)
        retention_days = int(get_config_service('migration_log_retention_days', 30))
        cutoff_date = dt.utcnow() - timedelta(days=retention_days)
        
        # 1. Limpa logs físicos antigos no disco
        log_dir = os.path.join(app.instance_path, 'logs', 'migrations')
        if os.path.exists(log_dir):
            for filename in os.listdir(log_dir):
                filepath = os.path.join(log_dir, filename)
                try:
                    if os.path.getmtime(filepath) < time.time() - (retention_days * 86400):
                        if os.path.isfile(filepath):
                            os.remove(filepath)
                except Exception as e:
                    print(f"Erro ao remover log físico de migração {filename}: {e}")

        # 2. Limpa migrações antigas e seus registros de log no banco de dados
        try:
            old_migrations = Migration.query.filter(
                Migration.status.in_(['Success', 'Failed']),
                Migration.finished_at < cutoff_date
            ).all()
            
            deleted_count = len(old_migrations)
            for migration in old_migrations:
                # Remove logs do banco associados a esta tarefa
                Log.query.filter_by(task_id=migration.task_id).delete()
                # Remove a migração
                db.session.delete(migration)
            
            db.session.commit()
            return deleted_count
        except Exception as e:
            db.session.rollback()
            print(f"Erro ao limpar migrações antigas do banco: {e}")
            return 0
