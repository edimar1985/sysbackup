import os
import json
import subprocess
from flask import current_app

_logged_docker_warning = False


def _simplify_container_name(name):
    """Normaliza nomes de containers para uma exibição mais limpa e simples."""
    if not name:
        return 'container'
    name = name.strip().replace('sis_bkprest_', '').replace('postgres', 'postgres')
    return name or 'container'


def _collect_container_runtime_metrics():
    """Coleta métricas do host e containers usando a API do Docker/Podman de forma assíncrona e performática."""
    from multiprocessing.pool import ThreadPool

    runtime = {
        'host': {
            'status': 'online',
            'cpu_percent': 0,
            'memory_percent': 0,
            'memory_used_mb': 0,
            'memory_total_mb': 0,
            'network_mbps': 0,
            'error': None,
            'source': 'local',
        },
        'containers': [],
        'available': True,
    }

    try:
        import psutil
        memory = psutil.virtual_memory()
        cpu_percent = psutil.cpu_percent(interval=None)
        net_io = psutil.net_io_counters()
        runtime['host'] = {
            'status': 'online',
            'cpu_percent': round(cpu_percent, 1),
            'memory_percent': round(memory.percent, 1),
            'memory_used_mb': round(memory.used / (1024 * 1024), 1),
            'memory_total_mb': round(memory.total / (1024 * 1024), 1),
            'network_mbps': round((net_io.bytes_sent + net_io.bytes_recv) / (1024 * 1024) * 8 / 60, 2),
            'error': None,
            'source': 'local',
        }
    except Exception as exc:
        # Fallback sem psutil para ler do procfs do Linux diretamente se disponível
        try:
            mem_total, mem_avail = 0, 0
            if os.path.exists('/proc/meminfo'):
                with open('/proc/meminfo', 'r') as f:
                    for line in f:
                        if line.startswith('MemTotal:'):
                            mem_total = int(line.split()[1]) * 1024
                        elif line.startswith('MemAvailable:'):
                            mem_avail = int(line.split()[1]) * 1024
            if mem_total > 0:
                mem_used = mem_total - mem_avail
                runtime['host'] = {
                    'status': 'online',
                    'cpu_percent': 0.0,
                    'memory_percent': round((mem_used / mem_total) * 100.0, 1),
                    'memory_used_mb': round(mem_used / (1024 * 1024), 1),
                    'memory_total_mb': round(mem_total / (1024 * 1024), 1),
                    'network_mbps': 0.0,
                    'error': f"psutil indisponível: {exc}. Usando fallback procfs.",
                    'source': 'local',
                }
            else:
                raise Exception("procfs indisponível")
        except Exception as fallback_exc:
            runtime['host']['error'] = f"psutil indisponível: {exc} | Fallback erro: {fallback_exc}"
            runtime['host']['status'] = 'unavailable'

    # Tenta ler as métricas do arquivo JSON gerado pelo coletor do host
    # Verifica múltiplos caminhos possíveis para o cache
    stats_json_candidates = [
        os.path.join(current_app.instance_path, 'logs', 'docker_stats.json'),
    ]
    app_dir = os.path.dirname(os.path.abspath(__file__))
    stats_json_candidates.append(os.path.join(app_dir, '..', 'instance', 'logs', 'docker_stats.json'))
    stats_json_candidates.append(os.path.join(app_dir, '..', '..', 'instance', 'logs', 'docker_stats.json'))

    for stats_json_path in stats_json_candidates:
        if os.path.exists(stats_json_path):
            try:
                import time as _time
                with open(stats_json_path, 'r', encoding='utf-8') as f:
                    cached_data = json.load(f)
                if _time.time() - cached_data.get('timestamp', 0) < 300:
                    runtime['containers'] = cached_data.get('containers', [])
                    runtime['available'] = bool(runtime['containers'])
                    if runtime['containers']:
                        return runtime
            except Exception as read_err:
                current_app.logger.warning(f"Aviso: Erro ao ler docker_stats.json ({stats_json_path}): {read_err}")

    # Estratégia 1: Coleta direta via Docker Python SDK (socket)
    try:
        import docker

        # Seleção dinâmica de socket para suportar tanto Docker (Windows/Linux) quanto Podman
        socket_url = None
        if os.path.exists('/run/podman/podman.sock') and not os.path.isdir('/run/podman/podman.sock'):
            socket_url = 'unix:///run/podman/podman.sock'
        elif os.path.exists('/var/run/docker.sock') and not os.path.isdir('/var/run/docker.sock'):
            socket_url = 'unix:///var/run/docker.sock'

        if socket_url:
            client = docker.DockerClient(base_url=socket_url)
        else:
            client = docker.from_env()

        docker_containers = client.containers.list(all=True)

        def fetch_container_stats(container):
            try:
                attrs = container.attrs or {}
                state = attrs.get('State', {})
                status = state.get('Status', 'unknown')
                name = _simplify_container_name(container.name)

                ports_list = []
                ports_dict = attrs.get('NetworkSettings', {}).get('Ports', {}) or {}
                for port, bindings in ports_dict.items():
                    if bindings:
                        ports_list.append(f"{bindings[0].get('HostPort')}:{port.split('/')[0]}")
                ports_str = ", ".join(ports_list)

                c_data = {
                    'id': container.id[:12],
                    'name': name,
                    'image': (attrs.get('Config') or {}).get('Image', 'unknown'),
                    'status': status,
                    'ports': ports_str,
                    'cpu_percent': 0.0,
                    'memory_percent': 0.0,
                    'memory_usage_mb': 0.0,
                    'network_rx_mb': 0.0,
                    'network_tx_mb': 0.0,
                }

                if status == 'running':
                    raw_stats = container.stats(stream=False)
                    stats = {}

                    if isinstance(raw_stats, dict):
                        stats = raw_stats
                    else:
                        try:
                            if hasattr(raw_stats, '__next__') or hasattr(raw_stats, 'next'):
                                first_item = next(raw_stats)
                            else:
                                first_item = raw_stats
                            if isinstance(first_item, dict):
                                stats = first_item
                            elif isinstance(first_item, (str, bytes)):
                                stats = json.loads(first_item)
                        except Exception as parse_err:
                            current_app.logger.warning(f"Erro ao converter stats do container {container.name}: {parse_err}")

                    cpu_stats = stats.get('cpu_stats', {}) if stats else {}
                    precpu_stats = stats.get('precpu_stats', {}) if stats else {}
                    cpu_total = cpu_stats.get('cpu_usage', {}).get('total_usage', 0) or 0
                    precpu_total = precpu_stats.get('cpu_usage', {}).get('total_usage', 0) or 0
                    system_cpu = cpu_stats.get('system_cpu_usage', 0) or 0
                    system_precpu = precpu_stats.get('system_cpu_usage', 0) or 0
                    cpu_delta = cpu_total - precpu_total
                    system_delta = system_cpu - system_precpu

                    if cpu_delta > 0 and system_delta > 0:
                        num_cpus = cpu_stats.get('online_cpus', len(cpu_stats.get('cpu_usage', {}).get('percpu_usage', []) or [1]))
                        c_data['cpu_percent'] = round((cpu_delta / system_delta) * num_cpus * 100.0, 1)

                    memory_stats = stats.get('memory_stats', {}) if stats else {}
                    mem_usage = memory_stats.get('usage', 0) or 0
                    mem_limit = memory_stats.get('limit', 0) or 0
                    c_data['memory_usage_mb'] = round(mem_usage / (1024 * 1024), 1)
                    if mem_limit > 0:
                        c_data['memory_percent'] = round((mem_usage / mem_limit) * 100.0, 1)

                    networks = stats.get('networks', {}) or {} if stats else {}
                    rx_bytes = sum(net.get('rx_bytes', 0) or 0 for net in networks.values())
                    tx_bytes = sum(net.get('tx_bytes', 0) or 0 for net in networks.values())
                    c_data['network_rx_mb'] = round(rx_bytes / (1024 * 1024), 2)
                    c_data['network_tx_mb'] = round(tx_bytes / (1024 * 1024), 2)

                return c_data
            except Exception as e:
                return {
                    'id': container.id[:12],
                    'name': _simplify_container_name(container.name),
                    'image': 'unknown',
                    'status': container.status if hasattr(container, 'status') else 'unavailable',
                    'ports': '',
                    'cpu_percent': 0.0,
                    'memory_percent': 0.0,
                    'memory_usage_mb': 0.0,
                    'network_rx_mb': 0.0,
                    'network_tx_mb': 0.0,
                    'error': str(e)
                }

        pool_size = max(1, min(len(docker_containers), 10))
        pool = ThreadPool(processes=pool_size)
        results = pool.map(fetch_container_stats, docker_containers)
        pool.close()
        pool.join()

        runtime['containers'] = results
        runtime['available'] = bool(results)
    except Exception as sdk_exc:
        # Estratégia 2: Fallback via subprocess (docker stats CLI)
        try:
            output = subprocess.check_output(
                ['docker', 'stats', '--no-stream', '--format', '{{json .}}'],
                text=True, timeout=20, stderr=subprocess.DEVNULL
            )
            lines = []
            for line in output.strip().split('\n'):
                if line.strip():
                    lines.append(json.loads(line))

            def _parse_size_to_mb(size_str):
                """Converte strings de tamanho (ex: 2.99MB, 7.06MiB, 1.2GB) para float em MB."""
                if not size_str:
                    return 0.0
                s = size_str.lower().strip()
                try:
                    if 'gb' in s or 'gib' in s:
                        return float(s.replace('gib', '').replace('gb', '').strip()) * 1024
                    if 'mb' in s or 'mib' in s:
                        return float(s.replace('mib', '').replace('mb', '').strip())
                    if 'kb' in s or 'kib' in s:
                        return float(s.replace('kib', '').replace('kb', '').strip()) / 1024
                    if 'b' in s:
                        return float(s.replace('b', '').strip()) / (1024 * 1024)
                    return float(s)
                except Exception:
                    return 0.0

            containers_cli = []
            for item in lines:
                name = item.get('Name') or item.get('name') or 'unknown'
                cid = item.get('Container') or item.get('id') or item.get('ID') or 'unknown'
                cpu = item.get('CPUPerc') or item.get('cpu_percent') or '0%'
                mem = item.get('MemUsage') or item.get('mem_usage') or '0B / 0B'
                mem_perc = item.get('MemPerc') or item.get('mem_percent') or '0%'
                net = item.get('NetIO') or item.get('net_io') or '0B / 0B'

                try:
                    cpu_val = float(str(cpu).replace('%', '').strip())
                except Exception:
                    cpu_val = 0.0

                try:
                    mem_perc_val = float(str(mem_perc).replace('%', '').strip())
                except Exception:
                    mem_perc_val = 0.0

                mem_usage_mb = 0.0
                if '/' in str(mem):
                    try:
                        mem_usage_mb = _parse_size_to_mb(str(mem).split('/')[0])
                    except Exception:
                        pass

                rx_mb, tx_mb = 0.0, 0.0
                if '/' in str(net):
                    try:
                        parts = str(net).split('/')
                        rx_mb = _parse_size_to_mb(parts[0])
                        tx_mb = _parse_size_to_mb(parts[1])
                    except Exception:
                        pass

                containers_cli.append({
                    'id': str(cid)[:12],
                    'name': _simplify_container_name(name),
                    'image': 'compose-service',
                    'status': 'running',
                    'ports': '',
                    'cpu_percent': round(cpu_val, 1),
                    'memory_percent': round(mem_perc_val, 1),
                    'memory_usage_mb': round(mem_usage_mb, 1),
                    'network_rx_mb': round(rx_mb, 2),
                    'network_tx_mb': round(tx_mb, 2),
                })

            # Enriquece com informações de portas e imagem via docker ps
            try:
                ps_output = subprocess.check_output(
                    ['docker', 'ps', '--format', '{{json .}}'],
                    text=True, timeout=10, stderr=subprocess.DEVNULL
                )
                ps_map = {}
                for line in ps_output.strip().split('\n'):
                    if line.strip():
                        ps_item = json.loads(line)
                        ps_name = ps_item.get('Names', '')
                        ps_map[ps_name] = ps_item

                for c in containers_cli:
                    for ps_name, ps_item in ps_map.items():
                        if _simplify_container_name(ps_name) == c['name']:
                            c['image'] = ps_item.get('Image', c['image'])
                            c['ports'] = ps_item.get('Ports', c['ports'])
                            c['status'] = ps_item.get('State', c['status'])
                            break
            except Exception:
                pass

            runtime['containers'] = containers_cli
            runtime['available'] = bool(containers_cli)
        except Exception as cli_exc:
            global _logged_docker_warning
            if not _logged_docker_warning:
                current_app.logger.warning(
                    f"Erro ao acessar Docker (SDK: {sdk_exc}) e CLI (subprocess: {cli_exc}). "
                    f"Verifique se o Docker socket está montado ou se o Docker CLI está disponível."
                )
                _logged_docker_warning = True
            runtime['available'] = False

    if not runtime['containers']:
        runtime['containers'] = [
            {'id': 'compose', 'name': 'web', 'image': 'compose-service', 'status': 'awaiting-status', 'ports': '5000:5000', 'cpu_percent': 0, 'memory_percent': 0, 'memory_usage_mb': 0, 'network_rx_mb': 0, 'network_tx_mb': 0},
            {'id': 'compose', 'name': 'worker', 'image': 'compose-service', 'status': 'awaiting-status', 'ports': '', 'cpu_percent': 0, 'memory_percent': 0, 'memory_usage_mb': 0, 'network_rx_mb': 0, 'network_tx_mb': 0},
            {'id': 'compose', 'name': 'flower', 'image': 'compose-service', 'status': 'awaiting-status', 'ports': '5555:5555', 'cpu_percent': 0, 'memory_percent': 0, 'memory_usage_mb': 0, 'network_rx_mb': 0, 'network_tx_mb': 0},
            {'id': 'compose', 'name': 'redis', 'image': 'compose-service', 'status': 'awaiting-status', 'ports': '6379:6379', 'cpu_percent': 0, 'memory_percent': 0, 'memory_usage_mb': 0, 'network_rx_mb': 0, 'network_tx_mb': 0},
            {'id': 'compose', 'name': 'postgres', 'image': 'compose-service', 'status': 'awaiting-status', 'ports': '5432:5432', 'cpu_percent': 0, 'memory_percent': 0, 'memory_usage_mb': 0, 'network_rx_mb': 0, 'network_tx_mb': 0},
        ]

    return runtime
