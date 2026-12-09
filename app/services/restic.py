import os
import shutil
import subprocess
import time
import json
import threading

class ResticService:
    """Serviço para gerenciar backups deduplicados usando Restic."""
    def __init__(self, repo_path, password):
        self.repo_path = repo_path
        self.env = os.environ.copy()
        self.env['RESTIC_PASSWORD'] = password
        self.env['RESTIC_REPOSITORY'] = repo_path
        # Tenta encontrar o binário, assume 'restic' no PATH se não achar
        self.restic_bin = shutil.which('restic') or 'restic'

    def is_installed(self):
        return shutil.which('restic') is not None

    def init_repo(self, log_callback=print):
        """Inicializa o repositório Restic se não existir."""
        if not os.path.exists(os.path.join(self.repo_path, 'config')):
            log_callback(f"Inicializando repositório Restic em: {self.repo_path}")
            os.makedirs(self.repo_path, exist_ok=True)
            try:
                subprocess.run([self.restic_bin, 'init'], env=self.env, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except subprocess.CalledProcessError as e:
                raise Exception(f"Falha ao inicializar repo Restic: {e.stderr.decode()}")

    def backup_stream(self, input_process, filename, tags=None, log_callback=print, progress_callback=None, backup_id=None, compression_level='auto'):
        """Realiza backup via stream (stdin) para o Restic."""
        cmd = [self.restic_bin, 'backup', '--stdin', '--stdin-filename', filename, '--json', f'--compression={compression_level}']
        if tags:
            for tag in tags:
                cmd.extend(['--tag', tag])
        
        log_callback(f"Iniciando backup deduplicado (Restic) para: {filename}")
        
        # Conecta a saída do processo de dump (input_process.stdout) à entrada do restic
        # Usando bufsize=0 e binary mode para evitar problemas de buffer e encoding
        process = subprocess.Popen(cmd, env=self.env, stdin=input_process.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        
        # Fecha o stdout do dump no processo pai para permitir que o pipe flua
        input_process.stdout.close()
        
        snapshot_id_container = {'id': None, 'size': 0}
        
        def read_stdout():
            from app.services import check_pause_state
            last_check = time.time()
            for line in iter(process.stdout.readline, b''):
                # Verifica pausa a cada 1s
                if backup_id and time.time() - last_check > 1:
                    check_pause_state(backup_id, log_callback)
                    last_check = time.time()

                try:
                    line_str = line.decode('utf-8', errors='ignore').strip()
                    if not line_str: continue
                    
                    # DEBUG: Loga linhas que não parecem ser status para diagnóstico
                    if '"message_type":"status"' not in line_str:
                        log_callback(f"Restic Output: {line_str}")

                    data = json.loads(line_str)
                    if data.get('message_type') == 'status':
                        if progress_callback:
                            try:
                                progress_callback(data.get('percent_done', 0))
                            except Exception:
                                # Ignora erros no callback (DB/UI) para não interromper o backup
                                pass
                    elif data.get('message_type') == 'snapshot':
                        snapshot_id_container['id'] = data.get('snapshot_id')
                        log_callback(f"DEBUG: Snapshot ID capturado: {data.get('snapshot_id')}")
                    elif data.get('message_type') == 'summary':
                        snapshot_id_container['size'] = data.get('total_bytes_processed', 0)
                        if not snapshot_id_container['id'] and data.get('snapshot_id'):
                            snapshot_id_container['id'] = data.get('snapshot_id')
                except json.JSONDecodeError:
                    log_callback(f"Restic Output (Raw): {line_str}")
                except Exception as e:
                    log_callback(f"Restic Output Reader Error: {e}")

        stdout_thread = threading.Thread(target=read_stdout)
        stdout_thread.start()
        
        stderr = process.stderr.read()
        stdout_thread.join()
        process.wait()
        
        if process.returncode != 0:
            raise Exception(f"Erro no Restic: {stderr.decode('utf-8', errors='ignore')}")
            
        if not snapshot_id_container['id']:
            log_callback(f"AVISO: Restic finalizou mas não retornou Snapshot ID. Stderr: {stderr.decode('utf-8', errors='ignore')}")

        return snapshot_id_container['id'] or "restic_snapshot", snapshot_id_container['size']

    def list_snapshots(self):
        """Lista todos os snapshots do repositório em formato JSON."""
        cmd = [self.restic_bin, 'snapshots', '--json']
        try:
            result = subprocess.run(cmd, env=self.env, capture_output=True, text=True, check=True)
            return json.loads(result.stdout)
        except subprocess.CalledProcessError as e:
            raise Exception(f"Falha ao listar snapshots Restic: {e.stderr}")

    def ls_snapshot(self, snapshot_id):
        """Lista arquivos dentro de um snapshot para auto-detecção."""
        cmd = [self.restic_bin, 'ls', snapshot_id, '--json']
        try:
            result = subprocess.run(cmd, env=self.env, capture_output=True, text=True, check=True)
            files = []
            for line in result.stdout.splitlines():
                try:
                    data = json.loads(line)
                    if data.get('type') == 'file':
                        files.append(data.get('path', '').lstrip('/'))
                except: pass
            return files
        except subprocess.CalledProcessError as e:
            raise Exception(f"Falha ao listar arquivos do snapshot: {e.stderr}")

    def restore_dump(self, snapshot_id, filename, output_path):
        """Restaura (dump) o conteúdo de um arquivo dentro do snapshot para o disco local."""
        # O comando 'dump' extrai o arquivo para stdout, que redirecionamos para o arquivo de destino
        cmd = [self.restic_bin, 'dump', snapshot_id, filename]
        try:
            with open(output_path, 'wb') as f:
                subprocess.run(cmd, env=self.env, check=True, stdout=f, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as e:
            raise Exception(f"Falha ao restaurar do Restic: {e.stderr.decode()}")

    def check_repo(self):
        """Verifica a integridade do repositório Restic."""
        cmd = [self.restic_bin, 'check']
        try:
            result = subprocess.run(cmd, env=self.env, capture_output=True, text=True, check=True)
            return True, result.stdout
        except subprocess.CalledProcessError as e:
            return False, (e.stderr or "") + "\n" + (e.stdout or "")

    def backup_from_iterator(self, iterator, filename, tags=None, log_callback=print, progress_callback=None, backup_id=None, compression_level='auto'):
        """Realiza backup consumindo um iterador de bytes (ex: download stream)."""
        cmd = [self.restic_bin, 'backup', '--stdin', '--stdin-filename', filename, '--json', f'--compression={compression_level}']
        if tags:
            for tag in tags:
                cmd.extend(['--tag', tag])
        
        log_callback(f"Iniciando backup deduplicado (Restic) via stream para: {filename}")
        
        # Abre processo com pipes binários
        process = subprocess.Popen(cmd, env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
        
        snapshot_id_container = {'id': None, 'size': 0, 'raw_output': []}
        
        def read_stdout():
            from app.services import check_pause_state
            last_check = time.time()
            for line in iter(process.stdout.readline, b''):
                # Verifica pausa a cada 1s
                if backup_id and time.time() - last_check > 1:
                    check_pause_state(backup_id, log_callback)
                    last_check = time.time()

                try:
                    line_str = line.decode('utf-8', errors='ignore').strip()
                    if not line_str: continue
                    data = json.loads(line_str)
                    if data.get('message_type') == 'status':
                        if progress_callback:
                            try:
                                progress_callback(data.get('percent_done', 0))
                            except Exception:
                                pass
                    elif data.get('message_type') == 'snapshot':
                        snapshot_id_container['id'] = data.get('snapshot_id')
                    elif data.get('message_type') == 'summary':
                        snapshot_id_container['size'] = data.get('total_bytes_processed', 0)
                        if not snapshot_id_container['id'] and data.get('snapshot_id'):
                            snapshot_id_container['id'] = data.get('snapshot_id')
                except:
                    if line_str:
                        log_callback(f"Restic Output (Raw): {line_str}")
        
        stdout_thread = threading.Thread(target=read_stdout)
        stdout_thread.start()
        
        try:
            # Nota: O loop de escrita no stdin também deve verificar pausa se possível,
            # mas como o Restic vai parar de ler se pausarmos o read_stdout (buffer cheio),
            # o write aqui vai bloquear naturalmente.
            # Adicionamos check explícito para resposta mais rápida na UI.
            from app.services import check_pause_state
            last_check_write = time.time()
            for chunk in iterator:
                if chunk:
                    try:
                        process.stdin.write(chunk)
                    except BrokenPipeError:
                        # Restic fechou o pipe (erro ou fim prematuro)
                        break
                    
                    if backup_id and time.time() - last_check_write > 1:
                        check_pause_state(backup_id, log_callback)
                        last_check_write = time.time()
            
            process.stdin.close()
            process.stdin = None # Evita erro "flush of closed file" no communicate
            
            stdout_thread.join()
            stderr = process.stderr.read()
            process.wait()
            
            if process.returncode != 0:
                raise Exception(f"Erro no Restic: {stderr.decode('utf-8', errors='replace')}")
            
            if not snapshot_id_container['id']:
                stderr_msg = stderr.decode('utf-8', errors='replace') if stderr else "Sem output de erro."
                log_callback(f"AVISO: Restic não retornou ID. Stderr: {stderr_msg}")
            
            return snapshot_id_container['id'] or "restic_snapshot", snapshot_id_container['size']
            
        except Exception as e:
            if process.stdin:
                try: process.stdin.close()
                except: pass
            process.kill()
            raise e
