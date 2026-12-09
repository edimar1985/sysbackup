#!/usr/bin/env python3
import os
import sys
import json
import subprocess
import time

# Resolve caminhos relativos ao arquivo do script
current_dir = os.path.dirname(os.path.abspath(__file__))

# Resolve múltiplos destinos para garantir que o contêiner consiga ler, independente da montagem do compose
path_inside_app = os.path.join(current_dir, 'instance', 'logs')
path_outside_app = os.path.abspath(os.path.join(current_dir, '..', 'instance', 'logs'))

output_paths = [
    os.path.join(path_inside_app, 'docker_stats.json'),
    os.path.join(path_outside_app, 'docker_stats.json')
]

def simplify_name(name):
    if not name:
        return 'container'
    return name.strip().replace('sis_bkprest_', '').replace('_1', '')

def parse_size_to_mb(size_str):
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
    except:
        return 0.0

def collect():
    lines = []
    
    # 1. Tenta rodar podman stats (retorna array JSON nativo)
    try:
        output = subprocess.check_output(['podman', 'stats', '--no-stream', '--format', 'json'], text=True, timeout=15)
        lines = json.loads(output)
    except Exception as podman_err:
        # 2. Se falhar, tenta docker stats (retorna JSON lines)
        try:
            output = subprocess.check_output(['docker', 'stats', '--no-stream', '--format', '{{json .}}'], text=True, timeout=15)
            for line in output.strip().split('\n'):
                if line.strip():
                    lines.append(json.loads(line))
        except Exception as docker_err:
            print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Erro: Não foi possível obter stats via Podman ({podman_err}) ou Docker ({docker_err})")
            return False

    containers = []
    for item in lines:
        name = item.get('Name') or item.get('name') or 'unknown'
        cid = item.get('Container') or item.get('id') or item.get('ID') or 'unknown'
        cpu = item.get('CPUPerc') or item.get('cpu_percent') or '0%'
        mem = item.get('MemUsage') or item.get('mem_usage') or '0B / 0B'
        mem_perc = item.get('MemPerc') or item.get('mem_percent') or '0%'
        net = item.get('NetIO') or item.get('net_io') or '0B / 0B'

        try:
            cpu_val = float(str(cpu).replace('%', '').strip())
        except:
            cpu_val = 0.0
            
        try:
            mem_perc_val = float(str(mem_perc).replace('%', '').strip())
        except:
            mem_perc_val = 0.0

        mem_usage_mb = 0.0
        if '/' in str(mem):
            try:
                mem_usage_mb = parse_size_to_mb(str(mem).split('/')[0])
            except:
                pass

        rx_mb, tx_mb = 0.0, 0.0
        if '/' in str(net):
            try:
                parts = str(net).split('/')
                rx_mb = parse_size_to_mb(parts[0])
                tx_mb = parse_size_to_mb(parts[1])
            except:
                pass

        containers.append({
            'id': cid[:12],
            'name': simplify_name(name),
            'status': 'running',
            'ports': '',
            'cpu_percent': round(cpu_val, 1),
            'memory_percent': round(mem_perc_val, 1),
            'memory_usage_mb': round(mem_usage_mb, 1),
            'network_rx_mb': round(rx_mb, 2),
            'network_tx_mb': round(tx_mb, 2)
        })

    # Coleta espaço de armazenamento de backups no host
    host_storage_path = '/app/backups'
    if not os.path.exists(host_storage_path):
        host_storage_path = '/backup/postgresql'
    if not os.path.exists(host_storage_path):
        host_storage_path = '/'

    storage_info = {
        'total_used': 0.0,
        'total_free': 0.0,
        'units': 'GB'
    }

    try:
        st = os.statvfs(host_storage_path)
        total_bytes = st.f_blocks * st.f_frsize
        free_bytes = st.f_bavail * st.f_frsize
        used_bytes = total_bytes - free_bytes

        if total_bytes > 500 * 1024 * 1024 * 1024:  # Maior que 500 GB
            storage_info['total_used'] = round(used_bytes / (1024 * 1024 * 1024 * 1024), 2)
            storage_info['total_free'] = round(free_bytes / (1024 * 1024 * 1024 * 1024), 2)
            storage_info['units'] = 'TB'
        else:
            storage_info['total_used'] = round(used_bytes / (1024 * 1024 * 1024), 2)
            storage_info['total_free'] = round(free_bytes / (1024 * 1024 * 1024), 2)
            storage_info['units'] = 'GB'
    except Exception as e:
        print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Erro ao ler estatísticas de disco no host: {e}")

    data = {
        'timestamp': time.time(),
        'storage': storage_info,
        'containers': containers
    }

    # Salva o arquivo nos destinos possíveis
    success = False
    for path in output_paths:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2)
            print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Métricas salvas com sucesso em: {path}")
            success = True
        except Exception as e:
            print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] Erro ao salvar em {path}: {e}")
            
    return success

if __name__ == '__main__':
    # Se o argumento '--daemon' ou '--loop' for passado, roda indefinidamente a cada 60s
    if '--daemon' in sys.argv or '--loop' in sys.argv:
        print("Iniciando coletor em modo Daemon (loop contínuo)...")
        while True:
            collect()
            time.sleep(60)
    else:
        collect()
