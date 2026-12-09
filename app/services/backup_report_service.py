import os
import io
import sys
import datetime
from datetime import timezone
from sqlalchemy.orm import joinedload
from sqlalchemy import or_

from app.models import db, Backup, Server
from app.utils import get_local_datetime, get_config

try:
    from zoneinfo import ZoneInfo
except ImportError:
    from dateutil.tz import gettz as ZoneInfo


def format_bytes_size(size_bytes):
    if not size_bytes or size_bytes <= 0:
        return "0 MB"
    mb = size_bytes / (1024 * 1024)
    if mb >= 1024:
        gb = mb / 1024
        if gb >= 1024:
            tb = gb / 1024
            return f"{tb:.2f} TB"
        return f"{gb:.2f} GB"
    return f"{mb:.2f} MB"


def classify_backup_process(backup):
    """
    Retorna a categorização exata do processo de backup discriminando entre
    Físico, Lógico ou WAL/Log:
    - method: 'FISICO', 'LOGICO', 'WAL'
    - process_name: 'FÍSICO (FULL)', 'FÍSICO (DIFF)', 'FÍSICO (INCR)', 'LÓGICO (FULL)', 'LÓGICO (DIFF)', 'WAL', 'LOG (TRANS)'
    - base_type: 'FULL', 'DIFF', 'INCR', 'WAL', 'LOG'
    """
    mode = (getattr(backup, 'mode', '') or '').strip().lower()
    b_type = (getattr(backup, 'backup_type', '') or 'full').strip().lower()
    filename = (getattr(backup, 'filename', '') or '').upper()
    server = getattr(backup, 'server', None)
    server_db_type = getattr(server, 'db_type', '') if server else ''

    # 1. WAL / Transaction Log
    if mode == 'wal' or b_type in ['log', 'tlog'] or '_WAL_' in filename:
        if server_db_type == 'sqlserver':
            return {
                'method': 'WAL',
                'process_name': 'LOG (TRANS)',
                'base_type': 'LOG'
            }
        return {
            'method': 'WAL',
            'process_name': 'WAL',
            'base_type': 'WAL'
        }

    # 2. Físico (pg_basebackup / cluster completo)
    is_physical = (mode == 'physical') or ('FULL_CLUSTER' in filename) or ('DIFF_CLUSTER' in filename)
    if is_physical:
        if b_type in ['diff', 'differential'] or 'DIFF' in filename:
            return {
                'method': 'FISICO',
                'process_name': 'FÍSICO (DIFF)',
                'base_type': 'DIFF'
            }
        elif b_type in ['incr', 'incremental'] or 'INCR' in filename:
            return {
                'method': 'FISICO',
                'process_name': 'FÍSICO (INCR)',
                'base_type': 'INCR'
            }
        else:
            return {
                'method': 'FISICO',
                'process_name': 'FÍSICO (FULL)',
                'base_type': 'FULL'
            }

    # 3. Lógico (pg_dump, mysqldump, mongodump, backup por banco)
    if b_type in ['diff', 'differential']:
        return {
            'method': 'LOGICO',
            'process_name': 'LÓGICO (DIFF)',
            'base_type': 'DIFF'
        }
    return {
        'method': 'LOGICO',
        'process_name': 'LÓGICO (FULL)',
        'base_type': 'FULL'
    }


def normalize_backup_type(backup):
    """Mantido para compatibilidade reversa com testes e chamadas legadas."""
    return classify_backup_process(backup)['base_type']


def normalize_status(status_str):
    """Normaliza o status para OK, FALHA ou EM ANDAMENTO."""
    st = (status_str or '').strip().lower()
    if st in ['success', 'completed', 'ok']:
        return 'OK'
    if st in ['failed', 'erro', 'error', 'falha']:
        return 'FALHA'
    if st in ['running', 'backing up', 'restoring', 'em andamento']:
        return 'EM ANDAMENTO'
    return status_str.upper() if status_str else 'N/A'


def get_backup_report_data(target_date_str=None, start_date_str=None, end_date_str=None, server_id=None, status_filter=None, user=None):
    """
    Compila e agrega os dados de backup para o relatório D-1 ou período especificado.
    Opera nativamente no timezone 'America/Sao_Paulo'.
    Discrimina explicitamente processos Físicos, Lógicos e WAL.
    """
    tz_name = get_config('system_timezone', 'America/Sao_Paulo')
    try:
        local_tz = ZoneInfo(tz_name)
    except Exception:
        local_tz = ZoneInfo('America/Sao_Paulo')

    now_local = datetime.datetime.now(timezone.utc).astimezone(local_tz)

    # Determina o intervalo de datas
    if start_date_str and end_date_str:
        try:
            start_date = datetime.datetime.strptime(start_date_str, '%Y-%m-%d').date()
            end_date = datetime.datetime.strptime(end_date_str, '%Y-%m-%d').date()
        except ValueError:
            target_date = (now_local - datetime.timedelta(days=1)).date()
            start_date, end_date = target_date, target_date
    elif target_date_str:
        try:
            target_date = datetime.datetime.strptime(target_date_str, '%Y-%m-%d').date()
            start_date, end_date = target_date, target_date
        except ValueError:
            target_date = (now_local - datetime.timedelta(days=1)).date()
            start_date, end_date = target_date, target_date
    else:
        # Padrão: D-1 (ontem)
        target_date = (now_local - datetime.timedelta(days=1)).date()
        start_date, end_date = target_date, target_date

    # Converte início e fim do dia local para UTC para filtrar o banco de dados
    start_local = datetime.datetime.combine(start_date, datetime.time.min).replace(tzinfo=local_tz)
    end_local = datetime.datetime.combine(end_date, datetime.time.max).replace(tzinfo=local_tz)

    start_utc = start_local.astimezone(timezone.utc).replace(tzinfo=None)
    end_utc = end_local.astimezone(timezone.utc).replace(tzinfo=None)

    # Inicia a consulta
    query = Backup.query.options(joinedload(Backup.server), joinedload(Backup.schedule)).filter(
        Backup.created_at >= start_utc,
        Backup.created_at <= end_utc
    )

    # Restrição de acesso por usuário
    if user and not getattr(user, 'is_administrator', True):
        servers_list = user.accessible_servers.all()
        schedules_list = user.accessible_schedules.all()
        acc_s_ids = [s.id for s in servers_list]
        acc_sch_ids = [s.id for s in schedules_list]
        query = query.filter(
            or_(Backup.server_id.in_(acc_s_ids), Backup.schedule_id.in_(acc_sch_ids))
        )

    # Filtro de servidor
    if server_id and server_id != 'all':
        query = query.filter(Backup.server_id == str(server_id))

    # Filtro de status
    if status_filter and status_filter != 'all':
        st_lower = status_filter.lower()
        if st_lower in ['ok', 'success']:
            query = query.filter(Backup.status.in_(['Success', 'Completed']))
        elif st_lower in ['falha', 'failed']:
            query = query.filter(Backup.status.ilike('failed'))

    backups = query.order_by(Backup.created_at.asc()).all()

    # Métricas Globais
    total_backups = len(backups)
    total_ok = 0
    total_failed = 0
    total_in_progress = 0
    total_bytes = 0

    # Contadores discriminados por Método (Físico, Lógico, WAL)
    proc_metrics = {
        'physical': {'total': 0, 'ok': 0, 'failed': 0},
        'logical': {'total': 0, 'ok': 0, 'failed': 0},
        'wal': {'total': 0, 'ok': 0, 'failed': 0}
    }

    # Agrupamento por Servidor / Instância
    servers_dict = {}

    for b in backups:
        st_norm = normalize_status(b.status)
        p_info = classify_backup_process(b)
        method = p_info['method']
        process_name = p_info['process_name']
        b_type_norm = p_info['base_type']

        size_b = b.size_bytes or 0
        total_bytes += size_b

        if st_norm == 'OK':
            total_ok += 1
        elif st_norm == 'FALHA':
            total_failed += 1
        else:
            total_in_progress += 1

        # Contabilidade por método
        m_key = 'physical' if method == 'FISICO' else ('wal' if method == 'WAL' else 'logical')
        proc_metrics[m_key]['total'] += 1
        if st_norm == 'OK':
            proc_metrics[m_key]['ok'] += 1
        elif st_norm == 'FALHA':
            proc_metrics[m_key]['failed'] += 1

        srv = b.server
        srv_id = b.server_id or 'unknown'
        if srv_id not in servers_dict:
            servers_dict[srv_id] = {
                'server_id': srv_id,
                'server_name': srv.name if srv else '[Servidor Excluído]',
                'host': srv.host if srv else 'N/A',
                'db_type': getattr(srv, 'db_type', 'postgres') if srv else 'postgres',
                'environment': srv._get_display_environment() if srv and hasattr(srv, '_get_display_environment') else (srv.environment if srv else 'PRD'),
                '_summary_by_process': {}, # (process_name, base_type, method, status) -> count
                '_databases': {},          # db_name -> {logical_statuses, phys_full_statuses, phys_diff_statuses, wal_statuses}
                'executions': [],
                'total': 0,
                'ok': 0,
                'failed': 0,
                'total_bytes': 0,
                'methods_summary': {
                    'physical': {'total': 0, 'ok': 0, 'failed': 0},
                    'logical': {'total': 0, 'ok': 0, 'failed': 0},
                    'wal': {'total': 0, 'ok': 0, 'failed': 0}
                }
            }

        srv_info = servers_dict[srv_id]
        srv_info['total'] += 1
        srv_info['total_bytes'] += size_b
        if st_norm == 'OK':
            srv_info['ok'] += 1
        elif st_norm == 'FALHA':
            srv_info['failed'] += 1

        srv_info['methods_summary'][m_key]['total'] += 1
        if st_norm == 'OK':
            srv_info['methods_summary'][m_key]['ok'] += 1
        elif st_norm == 'FALHA':
            srv_info['methods_summary'][m_key]['failed'] += 1

        # 1. Resumo por Processo Exato e Status
        key_proc = (process_name, b_type_norm, method, st_norm)
        srv_info['_summary_by_process'][key_proc] = srv_info['_summary_by_process'].get(key_proc, 0) + 1

        # 2. Detalhamento por Banco / Cluster
        raw_db_name = (b.database_name or 'N/A').strip()
        display_db_name = raw_db_name
        if raw_db_name.upper() == 'ALL':
            if method == 'FISICO':
                display_db_name = 'ALL [Cluster Completo]'
            elif method == 'WAL':
                display_db_name = 'ALL [WAL Archive]'
            else:
                display_db_name = 'ALL [Todos os Bancos]'

        if display_db_name not in srv_info['_databases']:
            srv_info['_databases'][display_db_name] = {
                'raw_name': raw_db_name,
                'name': display_db_name,
                'state_desc': 'ONLINE',
                'recovery_model_desc': 'SIMPLE' if srv_info['db_type'] == 'sqlserver' else ('ONLINE' if srv_info['db_type'] == 'postgres' else 'ACTIVE'),
                'logical_statuses': [],
                'physical_full_statuses': [],
                'physical_diff_statuses': [],
                'wal_statuses': []
            }

        db_entry = srv_info['_databases'][display_db_name]
        if method == 'FISICO':
            if b_type_norm == 'FULL':
                db_entry['physical_full_statuses'].append(st_norm)
            else:
                db_entry['physical_diff_statuses'].append(st_norm)
        elif method == 'WAL':
            db_entry['wal_statuses'].append(st_norm)
        else: # LOGICO
            db_entry['logical_statuses'].append(st_norm)

        # 3. Execução individual
        local_created = get_local_datetime(b.created_at)
        srv_info['executions'].append({
            'id': b.id,
            'time': local_created.strftime('%H:%M:%S') if local_created else '',
            'database_name': raw_db_name,
            'process_name': process_name,
            'method': method,
            'backup_type': b_type_norm,
            'mode': b.mode,
            'filename': b.filename,
            'size_formatted': format_bytes_size(size_b),
            'duration': b.duration or '0:00:00',
            'status': st_norm,
            'error_details': (b.error_details or '').strip()
        })

    # Consolidar listas e matrizes para cada servidor
    processed_servers = []
    for srv_id, srv_data in servers_dict.items():
        summary_list = []
        # Ordena: Físico Full, Físico Diff, Lógico Full, WAL
        method_order = {'FISICO': 1, 'LOGICO': 2, 'WAL': 3}
        sorted_procs = sorted(
            srv_data['_summary_by_process'].items(),
            key=lambda x: (method_order.get(x[0][2], 9), x[0][0], x[0][3])
        )
        for (proc_name, b_tp, mth, st), count in sorted_procs:
            summary_list.append({
                'processo': proc_name,
                'tipo': b_tp,
                'metodo': mth,
                'status': st,
                'quantidade': count
            })
        srv_data['summary_list'] = summary_list

        # Consolidar matriz de bancos de dados
        db_matrix = []
        for db_name in sorted(srv_data['_databases'].keys()):
            item = srv_data['_databases'][db_name]

            def resolve_col_status(status_list):
                if not status_list:
                    return '-'
                if all(s == 'OK' for s in status_list):
                    return 'OK'
                if any(s == 'FALHA' for s in status_list) and not any(s == 'OK' for s in status_list):
                    return 'FALHA'
                if any(s == 'OK' for s in status_list) and any(s == 'FALHA' for s in status_list):
                    return 'PARCIAL'
                return status_list[-1]

            logical_st = resolve_col_status(item['logical_statuses'])
            phys_full_st = resolve_col_status(item['physical_full_statuses'])
            phys_diff_st = resolve_col_status(item['physical_diff_statuses'])
            wal_st = resolve_col_status(item['wal_statuses'])

            # Compatibilidade reversa de nomes de colunas
            full_st = phys_full_st if phys_full_st != '-' else logical_st
            diff_st = phys_diff_st

            db_matrix.append({
                'database_name': item['name'],
                'raw_name': item['raw_name'],
                'state_desc': item['state_desc'],
                'recovery_model_desc': item['recovery_model_desc'],
                'backup_logical_status': logical_st,
                'backup_physical_full_status': phys_full_st,
                'backup_physical_diff_status': phys_diff_st,
                'backup_wal_status': wal_st,
                # Chaves legadas
                'backup_full_status': full_st,
                'backup_diff_status': diff_st,
                'backup_log_status': wal_st
            })

        srv_data['db_matrix'] = db_matrix
        srv_data['total_size_formatted'] = format_bytes_size(srv_data['total_bytes'])
        srv_data['success_rate'] = round((srv_data['ok'] / srv_data['total']) * 100, 1) if srv_data['total'] > 0 else 0

        # Remove campos internos temporários com chaves não serializáveis em JSON
        del srv_data['_summary_by_process']
        del srv_data['_databases']

        processed_servers.append(srv_data)

    # Ordena servidores por nome
    processed_servers.sort(key=lambda s: s['server_name'])

    success_rate = round((total_ok / total_backups) * 100, 1) if total_backups > 0 else 0

    return {
        'period': {
            'target_date': start_date.strftime('%Y-%m-%d'),
            'start_date': start_date.strftime('%Y-%m-%d'),
            'end_date': end_date.strftime('%Y-%m-%d'),
            'display_period': start_date.strftime('%d/%m/%Y') if start_date == end_date else f"{start_date.strftime('%d/%m/%Y')} a {end_date.strftime('%d/%m/%Y')}",
            'is_d1': (start_date == end_date and start_date == (now_local - datetime.timedelta(days=1)).date())
        },
        'metrics': {
            'total_backups': total_backups,
            'total_ok': total_ok,
            'total_failed': total_failed,
            'total_in_progress': total_in_progress,
            'success_rate': success_rate,
            'total_bytes': total_bytes,
            'total_size_formatted': format_bytes_size(total_bytes),
            'total_servers': len(processed_servers),
            'total_databases': sum(len(s['db_matrix']) for s in processed_servers),
            # Discriminação solicitada pelo usuário
            'physical': proc_metrics['physical'],
            'logical': proc_metrics['logical'],
            'wal': proc_metrics['wal']
        },
        'servers': processed_servers,
        'generated_at': now_local.strftime('%d/%m/%Y %H:%M:%S')
    }


def generate_backup_report_pdf(report_data):
    """
    Gera o documento PDF profissional (A4 paisagem) com base nos dados do relatório.
    Importa reportlab sob demanda (lazy-loading) para nunca impedir o boot da aplicação.
    """
    try:
        import reportlab
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.platypus import (
            SimpleDocTemplate, Paragraph, Table, TableStyle, Spacer, KeepTogether, PageBreak, HRFlowable
        )
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib import colors
        from reportlab.pdfgen import canvas
    except ImportError:
        import subprocess
        try:
            subprocess.run([sys.executable, '-m', 'pip', 'install', 'reportlab', 'pillow'], check=True, capture_output=True)
            import reportlab
            from reportlab.lib.pagesizes import A4, landscape
            from reportlab.platypus import (
                SimpleDocTemplate, Paragraph, Table, TableStyle, Spacer, KeepTogether, PageBreak, HRFlowable
            )
            from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
            from reportlab.lib import colors
            from reportlab.pdfgen import canvas
        except Exception as e:
            raise RuntimeError(f"O módulo reportlab é necessário para exportar em PDF. Instale com 'pip install reportlab pillow' ({e}).")

    class NumberedCanvas(canvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_page_states = []

        def showPage(self):
            self._saved_page_states.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            num_pages = len(self._saved_page_states)
            for state in self._saved_page_states:
                self.__dict__.update(state)
                self.draw_footer(num_pages)
                super().showPage()
            super().save()

        def draw_footer(self, page_count):
            self.saveState()
            self.setFont("Helvetica", 8)
            self.setFillColor(colors.HexColor('#64748B'))
            self.setStrokeColor(colors.HexColor('#CBD5E1'))
            self.setLineWidth(0.5)
            self.line(36, 30, 842 - 36, 30)

            footer_text = "SysBkpManager — Relatório de Auditoria e Conformidade de Backups"
            page_text = f"Página {self._pageNumber} de {page_count}"
            self.drawString(36, 18, footer_text)
            self.drawRightString(842 - 36, 18, page_text)
            self.restoreState()

    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=landscape(A4),
        leftMargin=36,
        rightMargin=36,
        topMargin=36,
        bottomMargin=42
    )

    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        'DocTitle',
        parent=styles['Normal'],
        fontName='Helvetica-Bold',
        fontSize=15,
        leading=18,
        textColor=colors.HexColor('#0F172A'),
        spaceAfter=2
    )

    subtitle_style = ParagraphStyle(
        'DocSubTitle',
        parent=styles['Normal'],
        fontName='Helvetica',
        fontSize=9,
        leading=13,
        textColor=colors.HexColor('#64748B'),
        spaceAfter=10
    )

    inst_header_style = ParagraphStyle(
        'InstHeader',
        fontName='Helvetica-Bold',
        fontSize=10,
        leading=13,
        textColor=colors.white
    )

    section_title_style = ParagraphStyle(
        'SectionTitle',
        fontName='Helvetica-Bold',
        fontSize=9,
        leading=12,
        textColor=colors.HexColor('#0F172A'),
        spaceBefore=6,
        spaceAfter=3
    )

    th_style = ParagraphStyle(
        'TableHeader',
        fontName='Helvetica-Bold',
        fontSize=8,
        leading=10,
        textColor=colors.HexColor('#1E293B'),
        alignment=1
    )

    td_style = ParagraphStyle(
        'TableCell',
        fontName='Helvetica',
        fontSize=8,
        leading=10,
        textColor=colors.HexColor('#334155')
    )

    td_center_style = ParagraphStyle(
        'TableCellCenter',
        parent=td_style,
        alignment=1
    )

    td_mono_style = ParagraphStyle(
        'TableCellMono',
        fontName='Courier',
        fontSize=8,
        leading=10,
        textColor=colors.HexColor('#1E293B')
    )

    badge_ok = ParagraphStyle(
        'BadgeOK',
        fontName='Helvetica-Bold',
        fontSize=8,
        leading=10,
        textColor=colors.HexColor('#15803D'),
        alignment=1
    )

    badge_fail = ParagraphStyle(
        'BadgeFail',
        fontName='Helvetica-Bold',
        fontSize=8,
        leading=10,
        textColor=colors.HexColor('#B91C1C'),
        alignment=1
    )

    badge_partial = ParagraphStyle(
        'BadgePartial',
        fontName='Helvetica-Bold',
        fontSize=8,
        leading=10,
        textColor=colors.HexColor('#B45309'),
        alignment=1
    )

    badge_na = ParagraphStyle(
        'BadgeNA',
        fontName='Helvetica',
        fontSize=8,
        leading=10,
        textColor=colors.HexColor('#94A3B8'),
        alignment=1
    )

    elements = []

    # 1. Cabeçalho Principal
    period_str = report_data['period']['display_period']
    elements.append(Paragraph("SysBkpManager — Relatório Diário de Backups por Processo", title_style))
    elements.append(Paragraph(f"Período de Referência: <b>{period_str}</b> | Emissão: {report_data['generated_at']}", subtitle_style))

    # 2. Resumo Executivo Geral (KPIs com Discriminação Físico, Lógico e WAL)
    m = report_data['metrics']
    phys = m.get('physical', {'total': 0, 'ok': 0, 'failed': 0})
    log = m.get('logical', {'total': 0, 'ok': 0, 'failed': 0})
    wal = m.get('wal', {'total': 0, 'ok': 0, 'failed': 0})

    kpi_data = [
        [
            Paragraph("<b>TOTAL GERAL</b>", td_center_style),
            Paragraph("<b>SUCESSO (OK)</b>", td_center_style),
            Paragraph("<b>FALHAS</b>", td_center_style),
            Paragraph("<b>BACKUPS FÍSICOS</b>", td_center_style),
            Paragraph("<b>BACKUPS LÓGICOS</b>", td_center_style),
            Paragraph("<b>BACKUPS WAL/LOG</b>", td_center_style),
            Paragraph("<b>VOLUME TOTAL</b>", td_center_style)
        ],
        [
            Paragraph(f"<font size=11><b>{m['total_backups']}</b></font>", td_center_style),
            Paragraph(f"<font size=11 color='#15803D'><b>{m['total_ok']}</b></font>", td_center_style),
            Paragraph(f"<font size=11 color='{'#B91C1C' if m['total_failed'] > 0 else '#64748B'}'><b>{m['total_failed']}</b></font>", td_center_style),
            Paragraph(f"<font size=11><b>{phys['total']}</b> (OK: {phys['ok']} | F: {phys['failed']})</font>", td_center_style),
            Paragraph(f"<font size=11><b>{log['total']}</b> (OK: {log['ok']} | F: {log['failed']})</font>", td_center_style),
            Paragraph(f"<font size=11><b>{wal['total']}</b> (OK: {wal['ok']} | F: {wal['failed']})</font>", td_center_style),
            Paragraph(f"<font size=11><b>{m['total_size_formatted']}</b></font>", td_center_style)
        ]
    ]

    kpi_table = Table(kpi_data, colWidths=[105, 105, 105, 125, 125, 125, 80])
    kpi_table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#F1F5F9')),
        ('BACKGROUND', (0, 1), (-1, 1), colors.HexColor('#FFFFFF')),
        ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#CBD5E1')),
        ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#E2E8F0')),
        ('TOPPADDING', (0, 0), (-1, -1), 4),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
    ]))
    elements.append(kpi_table)
    elements.append(Spacer(1, 12))

    if not report_data['servers']:
        elements.append(Spacer(1, 20))
        elements.append(Paragraph("<font color='#64748B'><i>Nenhum backup encontrado para o período e filtros selecionados.</i></font>", td_center_style))
        doc.build(elements, canvasmaker=NumberedCanvas)
        buf.seek(0)
        return buf

    # 3. Iteração por Servidor / Instância
    for idx, srv in enumerate(report_data['servers']):
        if idx > 0:
            elements.append(Spacer(1, 14))

        inst_elements = []

        header_text = f"<b>[*] [INSTÂNCIA] {srv['server_name']}</b> &nbsp;&nbsp;|&nbsp;&nbsp; Host: {srv['host']} &nbsp;&nbsp;|&nbsp;&nbsp; Engine: {srv['db_type'].upper()} &nbsp;&nbsp;|&nbsp;&nbsp; Ambiente: {srv['environment']}"
        inst_bar = Table([[Paragraph(header_text, inst_header_style)]], colWidths=[770])
        inst_bar.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#1E293B')),
            ('TOPPADDING', (0, 0), (-1, -1), 4),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 4),
            ('LEFTPADDING', (0, 0), (-1, -1), 8),
            ('RIGHTPADDING', (0, 0), (-1, -1), 8),
            ('BOX', (0, 0), (-1, -1), 1, colors.HexColor('#0F172A')),
        ]))
        inst_elements.append(inst_bar)
        inst_elements.append(Spacer(1, 5))

        inst_elements.append(Paragraph("<b>[+] 1. Resumo de backup (por Processo):</b>", section_title_style))
        
        sum_rows = [[
            Paragraph("<b>Processo / Método</b>", th_style),
            Paragraph("<b>Tipo Base</b>", th_style),
            Paragraph("<b>BackupStatus</b>", th_style),
            Paragraph("<b>Quantidade</b>", th_style)
        ]]

        if srv['summary_list']:
            for s_item in srv['summary_list']:
                st_color = badge_ok if s_item['status'] == 'OK' else (badge_fail if s_item['status'] == 'FALHA' else td_center_style)
                proc_name = s_item.get('processo') or s_item.get('tipo', 'FULL')
                base_tp = s_item.get('tipo', proc_name)
                sum_rows.append([
                    Paragraph(f"<b>{proc_name}</b>", td_center_style),
                    Paragraph(base_tp, td_center_style),
                    Paragraph(s_item['status'], st_color),
                    Paragraph(str(s_item['quantidade']), td_center_style)
                ])
        else:
            sum_rows.append([Paragraph("-", td_center_style), Paragraph("-", td_center_style), Paragraph("SEM REGISTRO", td_center_style), Paragraph("0", td_center_style)])

        sum_table = Table(sum_rows, colWidths=[150, 90, 90, 80])
        sum_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#F8FAFC')),
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#CBD5E1')),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#E2E8F0')),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ]))
        inst_elements.append(sum_table)
        inst_elements.append(Spacer(1, 6))

        inst_elements.append(Paragraph("<b>[+] 2. Detalhamento por Tipo e Resultado:</b>", section_title_style))

        matrix_rows = [[
            Paragraph("<b>DatabaseName</b>", ParagraphStyle('THLeft', parent=th_style, alignment=0)),
            Paragraph("<b>state_desc</b>", th_style),
            Paragraph("<b>recovery_model</b>", th_style),
            Paragraph("<b>Lógico (Full)</b>", th_style),
            Paragraph("<b>Físico (Full)</b>", th_style),
            Paragraph("<b>Físico (Diff)</b>", th_style),
            Paragraph("<b>WAL / Log</b>", th_style)
        ]]

        for db_row in srv['db_matrix']:
            def format_badge(val):
                if val == 'OK':
                    return Paragraph("<b>OK</b>", badge_ok)
                if val == 'FALHA':
                    return Paragraph("<b>FALHA</b>", badge_fail)
                if val == 'PARCIAL':
                    return Paragraph("<b>PARCIAL</b>", badge_partial)
                return Paragraph("-", badge_na)

            matrix_rows.append([
                Paragraph(f"<b>{db_row['database_name']}</b>", td_mono_style),
                Paragraph(db_row['state_desc'], td_center_style),
                Paragraph(db_row['recovery_model_desc'], td_center_style),
                format_badge(db_row.get('backup_logical_status', '-')),
                format_badge(db_row.get('backup_physical_full_status', '-')),
                format_badge(db_row.get('backup_physical_diff_status', '-')),
                format_badge(db_row.get('backup_wal_status', '-')),
            ])

        matrix_table = Table(matrix_rows, colWidths=[200, 80, 90, 100, 100, 100, 100])
        matrix_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#F8FAFC')),
            ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#CBD5E1')),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#E2E8F0')),
            ('TOPPADDING', (0, 0), (-1, -1), 3),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
        ]))
        inst_elements.append(matrix_table)

        failures = [ex for ex in srv['executions'] if ex['status'] == 'FALHA']
        if failures:
            inst_elements.append(Spacer(1, 5))
            inst_elements.append(Paragraph("<b>[!] Ocorrências de Falha Registradas:</b>", ParagraphStyle('WarnSec', parent=section_title_style, textColor=colors.HexColor('#B91C1C'))))
            err_rows = [[
                Paragraph("<b>Hora</b>", th_style),
                Paragraph("<b>Banco</b>", th_style),
                Paragraph("<b>Processo</b>", th_style),
                Paragraph("<b>Detalhes do Erro</b>", ParagraphStyle('ErrTH', parent=th_style, alignment=0))
            ]]
            for f in failures:
                err_rows.append([
                    Paragraph(f['time'], td_center_style),
                    Paragraph(f['database_name'], td_mono_style),
                    Paragraph(f.get('process_name', f['backup_type']), td_center_style),
                    Paragraph(f['error_details'][:150] + ('...' if len(f['error_details']) > 150 else ''), td_style)
                ])
            err_table = Table(err_rows, colWidths=[60, 130, 110, 470])
            err_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#FEE2E2')),
                ('BOX', (0, 0), (-1, -1), 0.5, colors.HexColor('#F87171')),
                ('INNERGRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#FECACA')),
                ('TOPPADDING', (0, 0), (-1, -1), 3),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 3),
            ]))
            inst_elements.append(err_table)

        elements.append(KeepTogether(inst_elements))

    doc.build(elements, canvasmaker=NumberedCanvas)
    buf.seek(0)
    return buf
