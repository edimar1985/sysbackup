import docker
import json
from multiprocessing.pool import ThreadPool

def _simplify_container_name(name):
    if not name:
        return 'container'
    return name.strip().replace('sis_bkprest_', '')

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
            'real_name': container.name,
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
            # Coleta stats de forma não-blocante (stream=False)
            raw_stats = container.stats(stream=False)
            stats = {}
            
            if isinstance(raw_stats, dict):
                stats = raw_stats
            else:
                # Trata retorno se for gerador/iterador (comum no Podman)
                if hasattr(raw_stats, '__next__') or hasattr(raw_stats, 'next'):
                    first_item = next(raw_stats)
                else:
                    first_item = raw_stats
                    
                if isinstance(first_item, dict):
                    stats = first_item
                elif isinstance(first_item, (str, bytes)):
                    stats = json.loads(first_item)
            
            # Cálculo de CPU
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
            
            # Cálculo de Memória
            memory_stats = stats.get('memory_stats', {}) if stats else {}
            mem_usage = memory_stats.get('usage', 0) or 0
            mem_limit = memory_stats.get('limit', 0) or 0
            c_data['memory_usage_mb'] = round(mem_usage / (1024 * 1024), 1)
            if mem_limit > 0:
                c_data['memory_percent'] = round((mem_usage / mem_limit) * 100.0, 1)
                
            # Cálculo de Rede
            networks = stats.get('networks', {}) or {} if stats else {}
            rx_bytes = sum(net.get('rx_bytes', 0) or 0 for net in networks.values())
            tx_bytes = sum(net.get('tx_bytes', 0) or 0 for net in networks.values())
            c_data['network_rx_mb'] = round(rx_bytes / (1024 * 1024), 2)
            c_data['network_tx_mb'] = round(tx_bytes / (1024 * 1024), 2)
            
        return c_data
    except Exception as e:
        import traceback
        return {
            'id': container.id[:12],
            'name': name,
            'real_name': container.name,
            'status': 'error',
            'error': str(e),
            'traceback': traceback.format_exc()
        }

if __name__ == '__main__':
    print("Conectando ao docker/podman socket...")
    try:
        client = docker.from_env()
        containers = client.containers.list(all=True)
        print(f"Encontrados {len(containers)} containers. Iniciando coleta em paralelo...\n")
        
        # Coleta os dados de forma assíncrona usando ThreadPool
        pool = ThreadPool(processes=min(len(containers), 10))
        results = pool.map(fetch_container_stats, containers)
        pool.close()
        pool.join()
        
        for r in results:
            print(f"Container: {r['real_name']} (Simplificado: {r['name']})")
            print(f"  Status: {r['status']}")
            if r.get('status') == 'error':
                print(f"  Erro de Coleta: {r['error']}")
                print(f"  Traceback:\n{r['traceback']}")
            else:
                print(f"  Portas: {r['ports']}")
                print(f"  CPU: {r['cpu_percent']}%")
                print(f"  Memória: {r['memory_usage_mb']} MB ({r['memory_percent']}%)")
                print(f"  Rede (TX/RX): {r['network_tx_mb']} MB / {r['network_rx_mb']} MB")
            print("-" * 50)
            
    except Exception as err:
        print(f"Erro ao conectar na API: {err}")

