import os
import time
import json
import subprocess
import io
import re
import threading
from uuid import uuid4
from datetime import datetime as dt, timedelta
from flask import current_app
import tempfile

from .models import db, Backup, CloudStorage, AuditLog, User, Role
from .config_utils import get_config
from .services import get_config_service, update_log, get_ai_client_service

try:
    from google import genai
except ImportError:
    genai = None
try:
    from openai import AzureOpenAI
except ImportError:
    AzureOpenAI = None

def get_current_traffic_limit(unit='bytes'):
    """
    Calcula o limite de banda atual baseado no horário.
    unit: 'bytes' (para Python/Boto3) ou 'bits' (para obsutil).
    """
    try:
        if get_config_service('throttle_enabled', 'False') != 'True':
            return 0
        
        start_h = int(get_config_service('throttle_start_hour', 8))
        end_h = int(get_config_service('throttle_end_hour', 18))
        limit_mbps = float(get_config_service('throttle_limit_mbps', 5))
        
        now = dt.now()
        if start_h <= now.hour < end_h:
            base = limit_mbps * 1024 * 1024
            return int(base * 8) if unit == 'bits' else int(base)
    except Exception:
        pass
    return 0

class ThrottledReader:
    """Wrapper para limitar a velocidade de leitura de bytes (Throttling)."""
    def __init__(self, data_bytes, speed_limit_bps):
        self._stream = io.BytesIO(data_bytes)
        self.speed_limit_bps = speed_limit_bps
        self.start_time = time.time()
        self.bytes_read = 0

    def read(self, size=-1):
        chunk = self._stream.read(size)
        if not chunk: return chunk
        
        self.bytes_read += len(chunk)
        elapsed = time.time() - self.start_time
        
        if elapsed > 0:
            expected_time = self.bytes_read / self.speed_limit_bps
            if expected_time > elapsed:
                time.sleep(expected_time - elapsed)
        return chunk

    def __getattr__(self, name):
        return getattr(self._stream, name)

class ResumableS3Uploader:
    """
    Gerencia uploads S3 multipart com suporte a retomada (resume) em caso de falha.
    Mantém um arquivo de estado local (.s3state) com o UploadID e partes enviadas.
    """
    def __init__(self, s3_client, bucket, key, filename, chunk_size=None, log_callback=print):
        self.s3 = s3_client
        self.bucket = bucket
        self.key = key
        self.filename = filename
        
        if chunk_size:
            self.chunk_size = chunk_size
        else:
            self.chunk_size = int(get_config_service('s3_chunk_size_mb', 100)) * 1024 * 1024
            
        self.log = log_callback
        self.state_file = f"{filename}.s3state"
        self.history_file = f"{filename}.upload_history"

    def upload(self, extra_args=None):
        file_size = os.path.getsize(self.filename)
        upload_id = None
        uploaded_parts = {}
        start_time = time.time()
        total_bytes_sent = 0

        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, 'r') as f:
                    state = json.load(f)
                    if state.get('key') == self.key and state.get('file_size') == file_size and state.get('mtime') == os.path.getmtime(self.filename):
                        upload_id = state.get('upload_id')
                        start_time = state.get('start_time', start_time)
                        total_bytes_sent = state.get('total_bytes_sent', 0)
                        self.log(f"Retomando upload S3 (ID: {upload_id})...")
            except Exception as e:
                self.log(f"Aviso: Erro ao ler estado de upload anterior: {e}")

        if not upload_id:
            self.log("Iniciando novo Multipart Upload S3 (Resumable)...")
            resp = self.s3.create_multipart_upload(Bucket=self.bucket, Key=self.key, **(extra_args or {}))
            upload_id = resp['UploadId']
            self._save_state(upload_id, file_size, [], start_time, total_bytes_sent)
        else:
            try:
                paginator = self.s3.get_paginator('list_parts')
                for page in paginator.paginate(Bucket=self.bucket, Key=self.key, UploadId=upload_id):
                    if 'Parts' in page:
                        for p in page['Parts']:
                            uploaded_parts[p['PartNumber']] = p['ETag']
            except Exception as e:
                self.log(f"Erro ao listar partes (UploadID pode ter expirado): {e}. Iniciando novo.")
                resp = self.s3.create_multipart_upload(Bucket=self.bucket, Key=self.key, **(extra_args or {}))
                upload_id = resp['UploadId']
                uploaded_parts = {}
                self._save_state(upload_id, file_size, [], start_time, total_bytes_sent)

        parts = []
        part_number = 1
        total_parts = (file_size + self.chunk_size - 1) // self.chunk_size
        max_retries = int(get_config_service('s3_max_retries', 5))
        
        with open(self.filename, 'rb') as f:
            while True:
                data = f.read(self.chunk_size)
                if not data: break
                
                if part_number in uploaded_parts:
                    parts.append({'PartNumber': part_number, 'ETag': uploaded_parts[part_number]})
                    if part_number % 5 == 0: self.log(f"Parte {part_number}/{total_parts} já enviada (Skipped).")
                    self._save_state(upload_id, file_size, parts, start_time, total_bytes_sent)
                else:
                    for attempt in range(max_retries):
                        try:
                            self.log(f"Enviando parte {part_number}/{total_parts}...")
                            total_bytes_sent += len(data)
                            
                            limit = get_current_traffic_limit(unit='bytes')
                            body = data
                            if limit > 0:
                                self.log(f"Throttling ativo: {limit/1024/1024:.1f} MB/s")
                                body = ThrottledReader(data, limit)

                            resp = self.s3.upload_part(Bucket=self.bucket, Key=self.key, PartNumber=part_number, UploadId=upload_id, Body=body)
                            parts.append({'PartNumber': part_number, 'ETag': resp['ETag']})
                            self._save_state(upload_id, file_size, parts, start_time, total_bytes_sent)
                            break
                        except Exception as e:
                            if attempt == max_retries - 1: raise Exception(f"Falha ao enviar parte {part_number} após {max_retries} tentativas: {e}")
                            time.sleep(2 * (attempt + 1))
                part_number += 1

        self.log("Finalizando Multipart Upload...")
        self.s3.complete_multipart_upload(Bucket=self.bucket, Key=self.key, UploadId=upload_id, MultipartUpload={'Parts': parts})
        
        end_time = time.time()
        duration = end_time - start_time
        try:
            with open(self.history_file, 'w') as f:
                json.dump({
                    'status': 'completed',
                    'file_size': file_size,
                    'total_bytes_sent': total_bytes_sent,
                    'duration': duration,
                    'avg_speed': total_bytes_sent / duration if duration > 0 else 0,
                    'finished_at': end_time,
                    'parts_count': len(parts)
                }, f)
        except Exception as e:
            self.log(f"Erro ao salvar histórico de upload: {e}")

        if os.path.exists(self.state_file): os.remove(self.state_file)
        self.log("Upload S3 concluído com sucesso.")

    def _save_state(self, upload_id, file_size, parts, start_time, total_bytes_sent):
        with open(self.state_file, 'w') as f:
            json.dump({
                'upload_id': upload_id, 
                'key': self.key, 
                'file_size': file_size, 
                'mtime': os.path.getmtime(self.filename),
                'parts': parts,
                'chunk_size': self.chunk_size,
                'start_time': start_time,
                'total_bytes_sent': total_bytes_sent
            }, f)

def _resolve_environment_folder(server):
    """Auxiliar para converter a string ou display do ambiente nas siglas exatas (DEV, PREPRD, PRD)."""
    if not server:
        return "PRD"
    raw_env = (getattr(server, 'environment', '') or '').upper()
    display_env = (server._get_display_environment() if hasattr(server, '_get_display_environment') else '').upper()
    
    combined = f"{raw_env}|{display_env}"
    if 'PRE' in combined or 'STAGE' in combined:
        return 'PREPRD'
    elif 'DEV' in combined or 'DES' in combined:
        return 'DEV'
    return 'PRD'

def _run_obsutil_with_stall_detection(command, env, log_callback, stall_timeout_seconds=1800, poll_interval=2.0):
    """
    Executa obsutil cp drenando stdout/stderr em thread dedicada (evita deadlock de pipe)
    e monitorando atividade em tempo real. Se o processo ficar totalmente congelado sem
    produzir nenhum byte de saída por `stall_timeout_seconds`, encerra o processo para
    evitar travamento permanente de slots do Celery Worker.
    """
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env=env,
    )

    output_buffer = []
    last_activity = [time.time()]

    def _reader():
        pending = ""
        try:
            while True:
                chunk = process.stdout.read(4096)
                if not chunk:
                    break
                last_activity[0] = time.time()
                text = chunk.decode('utf-8', errors='ignore').replace('\r', '\n')
                pending += text
                while '\n' in pending:
                    line, pending = pending.split('\n', 1)
                    stripped = line.strip()
                    if stripped:
                        output_buffer.append(stripped)
                        if len(output_buffer) > 200:
                            del output_buffer[:-200]
                        if log_callback:
                            try:
                                log_callback(stripped)
                            except Exception:
                                pass
            if pending.strip():
                stripped = pending.strip()
                output_buffer.append(stripped)
                if log_callback:
                    try:
                        log_callback(stripped)
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            try:
                if process.stdout:
                    process.stdout.close()
            except Exception:
                pass

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

    stalled = False
    while process.poll() is None:
        if (time.time() - last_activity[0]) >= stall_timeout_seconds:
            stalled = True
            try:
                process.terminate()
                process.wait(timeout=5)
            except Exception:
                try:
                    process.kill()
                    process.wait(timeout=5)
                except Exception:
                    pass
            break
        time.sleep(poll_interval)

    reader_thread.join(timeout=5)

    if stalled:
        mins = round(stall_timeout_seconds / 60, 1)
        raise TimeoutError(
            f"Upload obsutil interrompido por inatividade/travamento ({mins} min sem nenhuma resposta). "
            f"Slot do worker liberado automaticamente."
        )

    return process.returncode, output_buffer


def upload_backup_to_cloud(local_path, filename, task_id, log_callback):
    with db.session.no_autoflush:
        backup = Backup.query.filter_by(task_id=task_id).first()
        if not backup or not backup.cloud_storage or not backup.cloud_storage.is_active:
            return
        
        storage = backup.cloud_storage
        provider = storage.provider.upper()
        bucket_name = storage.bucket_name
        access_key = storage.access_key
        secret_key = storage.get_secret_key()
        endpoint_url = storage.endpoint_url
        region_name = storage.region
        
        cloud_base_folder = get_config_service('cloud_base_folder', 'SYSBACKUPMANAGER')
        limit_bits = get_current_traffic_limit(unit='bits')
        try:
            obsutil_stall_timeout = int(get_config_service('obsutil_stall_timeout', '1800'))
        except Exception:
            obsutil_stall_timeout = 1800
        
        server_folder = backup.server.name.replace(' ', '_') if backup.server else "Unknown_Server"
        # MODIFICADO: Agora mapeia de forma limpa para corresponder ao padrão local (DEV, PREPRD, PRD)
        environment_folder = _resolve_environment_folder(backup.server)
        date_folder = backup.created_at.strftime('%Y-%m-%d')
        immutable_days = backup.schedule.immutable_days if (backup.schedule and backup.schedule.immutable_days) else 0

    # CRÍTICO: Encerra a transação de leitura do PostgreSQL ANTES de iniciar upload em rede
    # para nunca manter conexão 'idle in transaction' durante horas de transferência.
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()

    if not provider or not bucket_name:
        log_callback("Aviso: Armazenamento em nuvem configurado, mas provedor ou bucket não definidos.")
        return

    try:
        if not os.path.isfile(local_path):
            raise Exception(f"Caminho local não é um arquivo válido para upload: {local_path}")

        cloud_key = f"{cloud_base_folder}/{environment_folder}/{server_folder}/{date_folder}/{filename}"
        extra_args = {}
        if immutable_days > 0:
            retain_until = dt.utcnow() + timedelta(days=immutable_days)
            extra_args['ObjectLockMode'] = 'COMPLIANCE'
            extra_args['ObjectLockRetainUntilDate'] = retain_until
            log_callback(f"🔒 Aplicando Object Lock (COMPLIANCE) até {retain_until.strftime('%Y-%m-%d')}")

        if provider == 'HUAWEI':
            log_callback(f"\n--- UPLOAD PARA NUVEM (HUAWEI via obsutil) ---")
            
            bucket_name = bucket_name.replace('obs://', '').strip('/')
            config_path = None
            try:
                if not all([access_key, secret_key, endpoint_url]):
                    raise Exception("Access Key, Secret Key e Endpoint são obrigatórios para obsutil.")

                clean_endpoint = endpoint_url.replace('obs://', '').replace('http://', '').replace('https://', '').strip('/')
                final_endpoint = f"https://{clean_endpoint}"

                # Isola o diretório temporário no /tmp (contorna erros de concorrência/permissões)
                temp_dir = '/tmp'
                os.makedirs(temp_dir, exist_ok=True)
                config_path = os.path.join(temp_dir, f'obsutil_{task_id}.conf')
                
                obs_env = os.environ.copy()
                obs_env['TZ'] = 'UTC'
                
                try:
                    log_callback(f"DEBUG: Using strict temporary folder={temp_dir}, config_path={config_path}")
                except Exception:
                    pass

                try:
                    try:
                        with open(config_path, 'w'):
                            pass
                    except Exception:
                        pass
                    subprocess.run(
                        ['obsutil', 'config', '-i', access_key, '-k', secret_key, '-e', final_endpoint, '-config', config_path],
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=obs_env,
                        timeout=60,
                    )
                    obs_destination = f"obs://{bucket_name}/{cloud_key}"
                    command = ['obsutil', 'cp', local_path, obs_destination, '-config', config_path, '-f', '-u']
                except Exception as e:
                    err_msg = None
                    try:
                        err_msg = e.stderr.decode('utf-8', errors='ignore') if getattr(e, 'stderr', None) else str(e)
                    except Exception:
                        err_msg = str(e)
                    log_callback(f"Aviso: obsutil config falhou (will fallback to boto3): {err_msg}")
                    try:
                        import boto3
                        s3_kwargs = {'aws_access_key_id': access_key, 'aws_secret_access_key': secret_key}
                        ep = clean_endpoint
                        if ep:
                            if not ep.startswith('http'):
                                ep = f"https://{ep}"
                            s3_kwargs['endpoint_url'] = ep
                        s3 = boto3.client('s3', **s3_kwargs)
                        uploader = ResumableS3Uploader(s3, bucket_name, cloud_key, local_path, log_callback=log_callback)
                        uploader.upload(extra_args=extra_args if extra_args else None)
                        log_callback("Upload via boto3 (fallback) concluído com sucesso.")
                        return
                    except Exception as ex2:
                        raise Exception(f"obsutil config falhou: {err_msg}; boto3 fallback também falhou: {ex2}")
                
                if limit_bits > 0:
                    log_callback(f"Throttling ativo (obsutil): {limit_bits/8/1024/1024:.1f} MB/s")
                    try:
                        with open(config_path, 'r') as f: content = f.read()
                        if 'trafficLimit=' in content: content = re.sub(r'trafficLimit=.*', f'trafficLimit={limit_bits}', content)
                        elif '[Basic]' in content: content = content.replace('[Basic]', f'[Basic]\ntrafficLimit={limit_bits}')
                        else: content += f"\ntrafficLimit={limit_bits}\n"
                        with open(config_path, 'w') as f: f.write(content)
                    except Exception as e:
                        log_callback(f"Aviso: Falha ao configurar throttling no arquivo: {e}")

                checkpoint_dir = os.path.dirname(local_path)
                # CORREÇÃO: Utilizando a flag correta '-cpd' em substituição à flag inválida '-checkpoint-dir'
                command.extend(['-cpd', checkpoint_dir])

                log_callback(f"Iniciando upload com obsutil (Resumable | stall timeout: {obsutil_stall_timeout}s)...")
                returncode, output_buffer = _run_obsutil_with_stall_detection(
                    command,
                    env=obs_env,
                    log_callback=log_callback,
                    stall_timeout_seconds=obsutil_stall_timeout,
                )
                if returncode != 0:
                    error_details = "\n".join(output_buffer[-10:]) if output_buffer else "Sem saída capturada."
                    raise Exception(f"Falha no upload com obsutil (Código {returncode}). Detalhes:\n{error_details}")
                
                log_callback("Upload com obsutil concluído com sucesso.")
            except FileNotFoundError:
                raise Exception('Comando "obsutil" não encontrado. Verifique se ele está instalado no container.')
            finally:
                if config_path and os.path.exists(config_path): os.remove(config_path)

        elif provider in ['AWS', 'S3', 'MINIO', 'GOOGLE', 'AZURE']:
            import boto3
            s3_kwargs = {'aws_access_key_id': access_key, 'aws_secret_access_key': secret_key}
            if endpoint_url:
                endpoint_url = endpoint_url.strip()
                if endpoint_url.startswith('obs://'): endpoint_url = endpoint_url.replace('obs://', '')
                if not endpoint_url.startswith('http'): endpoint_url = f"https://{endpoint_url}"
                s3_kwargs['endpoint_url'] = endpoint_url
            if region_name: s3_kwargs['region_name'] = region_name

            s3 = boto3.client('s3', **s3_kwargs)
            uploader = ResumableS3Uploader(s3, bucket_name, cloud_key, local_path, log_callback=log_callback)
            uploader.upload(extra_args=extra_args if extra_args else None)
        else:
            log_callback(f"Provedor de nuvem '{provider}' não suportado para upload.")
            return
    except Exception as e:
        log_callback(f"Erro no upload para nuvem: {str(e)}")
        update_log(task_id, f"Erro no upload: {str(e)}", level='ERROR')
        raise

def delete_backup_from_cloud(backup):
    if not backup.cloud_storage:
        return
    try:
        storage = backup.cloud_storage
        provider = storage.provider.upper()
        bucket_name = storage.bucket_name
        cloud_filename = backup.filename
        server_folder = backup.server.name.replace(' ', '_') if backup.server else "Unknown_Server"
        # MODIFICADO: Mantém o mapeamento normativo no delete
        environment_folder = _resolve_environment_folder(backup.server)
        date_folder = backup.created_at.strftime('%Y-%m-%d')
        
        cloud_base_folder = get_config_service('cloud_base_folder', 'SYSBACKUPMANAGER')
        cloud_paths = [f"{cloud_base_folder}/{environment_folder}/{server_folder}/{date_folder}/{cloud_filename}", f"{server_folder}/{date_folder}/{cloud_filename}", cloud_filename]

        if provider == 'HUAWEI':
            access_key = storage.access_key
            secret_key = storage.get_secret_key()
            endpoint_url = storage.endpoint_url
            if not all([access_key, secret_key, endpoint_url]): return
            sanitized_endpoint = endpoint_url.replace('obs://', '').replace('http://', '').replace('https://', '').strip('/')
            
            temp_dir = '/tmp'
            os.makedirs(temp_dir, exist_ok=True)
            config_path = os.path.join(temp_dir, f'obsutil_del_{backup.task_id}.conf')
            obs_env = os.environ.copy()
            obs_env['TZ'] = 'UTC'
            try:
                try:
                    with open(config_path, 'w'):
                        pass
                except Exception:
                    pass
                subprocess.run(['obsutil', 'config', '-i', access_key, '-k', secret_key, '-e', f"https://{sanitized_endpoint}", '-config', config_path], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=obs_env)
                for path in cloud_paths:
                    obs_path = f"obs://{bucket_name}/{path}"
                    subprocess.run(['obsutil', 'rm', obs_path, '-f', '-config', config_path], check=False, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=obs_env)
            finally:
                if os.path.exists(config_path): os.remove(config_path)
        elif provider in ['AWS', 'S3', 'MINIO', 'GOOGLE', 'AZURE']:
            import boto3
            s3_kwargs = {'aws_access_key_id': storage.access_key, 'aws_secret_access_key': storage.get_secret_key()}
            if storage.endpoint_url: s3_kwargs['endpoint_url'] = storage.endpoint_url
            if storage.region: s3_kwargs['region_name'] = storage.region
            s3 = boto3.client('s3', **s3_kwargs)
            for path in cloud_paths:
                s3.delete_object(Bucket=bucket_name, Key=path)
    except Exception as e:
        print(f"Erro ao deletar da nuvem: {e}")

def download_backup_from_cloud(backup, download_dir):
    if not backup.cloud_storage:
        raise Exception("Armazenamento em nuvem não configurado.")
    storage = backup.cloud_storage
    provider = storage.provider.upper()
    bucket_name = storage.bucket_name
    remote_filename = backup.filename
    
    if not os.path.splitext(remote_filename)[1] and backup.backup_format != 'restic':
        remote_filename += '.zip'
    if backup.encryption_enabled and not remote_filename.endswith('.enc'):
        remote_filename += '.enc'
    server_folder = backup.server.name.replace(' ', '_') if backup.server else "Unknown_Server"
    # MODIFICADO: Mantém o mapeamento normativo no download
    environment_folder = _resolve_environment_folder(backup.server)
    date_folder = backup.created_at.strftime('%Y-%m-%d')
    
    cloud_base_folder = get_config_service('cloud_base_folder', 'SYSBACKUPMANAGER')
    cloud_key = f"{cloud_base_folder}/{environment_folder}/{server_folder}/{date_folder}/{remote_filename}"
    local_path = os.path.join(download_dir, remote_filename)
    
    if provider == 'HUAWEI':
        access_key = storage.access_key
        secret_key = storage.get_secret_key()
        endpoint_url = storage.endpoint_url
        sanitized_endpoint = endpoint_url.replace('obs://', '').replace('http://', '').replace('https://', '').strip('/')
        
        temp_dir = '/tmp'
        os.makedirs(temp_dir, exist_ok=True)
        config_path = os.path.join(temp_dir, f'obsutil_dl_{uuid4()}.conf')
        obs_env = os.environ.copy()
        obs_env['TZ'] = 'UTC'
        try:
            try:
                with open(config_path, 'w'):
                    pass
            except Exception:
                pass
            subprocess.run(['obsutil', 'config', '-i', access_key, '-k', secret_key, '-e', f"https://{sanitized_endpoint}", '-config', config_path], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=obs_env)
            obs_path = f"obs://{bucket_name}/{cloud_key}"
            try:
                subprocess.run(['obsutil', 'cp', obs_path, local_path, '-config', config_path], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=obs_env)
            except subprocess.CalledProcessError as e:
                stderr = e.stderr.decode('utf-8', errors='ignore') if e.stderr else ""
                if e.returncode == 6 or "404" in stderr:
                    raise Exception(f"Arquivo não encontrado na nuvem (Caminho: {cloud_key}).")
                raise Exception(f"Erro no obsutil (Código {e.returncode}): {stderr}")
        finally:
            if os.path.exists(config_path): os.remove(config_path)
    elif provider in ['AWS', 'S3', 'MINIO', 'GOOGLE', 'AZURE']:
        import boto3
        s3_kwargs = {'aws_access_key_id': storage.access_key, 'aws_secret_access_key': storage.get_secret_key()}
        if storage.endpoint_url: s3_kwargs['endpoint_url'] = storage.endpoint_url
        if storage.region: s3_kwargs['region_name'] = storage.region
        s3 = boto3.client('s3', **s3_kwargs)
        s3.download_file(bucket_name, cloud_key, local_path)
    return local_path

def list_cloud_files(storage):
    files = []
    provider = storage.provider.upper()
    bucket_name = storage.bucket_name
    try:
        if provider == 'HUAWEI':
            access_key = storage.access_key
            secret_key = storage.get_secret_key()
            endpoint_url = storage.endpoint_url
            sanitized_endpoint = endpoint_url.replace('obs://', '').replace('http://', '').replace('https://', '').strip('/')
            
            temp_dir = '/tmp'
            os.makedirs(temp_dir, exist_ok=True)
            config_path = os.path.join(temp_dir, f'obsutil_ls_{uuid4()}.conf')
            obs_env = os.environ.copy()
            obs_env['TZ'] = 'UTC'
            try:
                try:
                    with open(config_path, 'w'):
                        pass
                except Exception:
                    pass
                subprocess.run(['obsutil', 'config', '-i', access_key, '-k', secret_key, '-e', f"https://{sanitized_endpoint}", '-config', config_path], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=obs_env)
                command = ['obsutil', 'ls', f'obs://{bucket_name}', '-recursive', '-config', config_path]
                process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='ignore', env=obs_env)
                stdout, stderr = process.communicate()
                if process.returncode == 0:
                    for line in stdout.splitlines():
                        if 'obs://' in line and not line.endswith('/'):
                            parts = line.split(f'obs://{bucket_name}/')
                            if len(parts) > 1: files.append(parts[1])
                else:
                    obs_err = stderr or stdout
                    try:
                        import boto3
                        s3_kwargs = {'aws_access_key_id': access_key, 'aws_secret_access_key': secret_key}
                        if endpoint_url:
                            ep = endpoint_url.strip()
                            if ep.startswith('obs://'):
                                ep = ep.replace('obs://', '')
                            if not ep.startswith('http'):
                                ep = f"https://{ep}"
                            s3_kwargs['endpoint_url'] = ep
                        s3 = boto3.client('s3', **s3_kwargs)
                        paginator = s3.get_paginator('list_objects_v2')
                        for page in paginator.paginate(Bucket=bucket_name):
                            if 'Contents' in page:
                                for obj in page['Contents']:
                                    files.append(obj['Key'])
                    except Exception:
                        raise Exception(f"obsutil failed: {process.returncode} {obs_err}")
            finally:
                if os.path.exists(config_path): os.remove(config_path)
        elif provider in ['AWS', 'S3', 'MINIO', 'GOOGLE', 'AZURE']:
            import boto3
            s3_kwargs = {'aws_access_key_id': storage.access_key, 'aws_secret_access_key': storage.get_secret_key()}
            if storage.endpoint_url: s3_kwargs['endpoint_url'] = storage.endpoint_url
            if storage.region: s3_kwargs['region_name'] = storage.region
            s3 = boto3.client('s3', **s3_kwargs)
            paginator = s3.get_paginator('list_objects_v2')
            for page in paginator.paginate(Bucket=bucket_name):
                if 'Contents' in page:
                    for obj in page['Contents']: files.append(obj['Key'])
    except Exception as e:
        print(f"Erro ao listar arquivos na nuvem: {e}")
        raise e
    return files

def check_cloud_file_exists(backup):
    if not backup.cloud_storage:
        return False, "Storage não configurado"
    storage = backup.cloud_storage
    provider = storage.provider.upper()
    bucket_name = storage.bucket_name
    base_filename = backup.filename
    possible_filenames = [f"{base_filename}.zip.enc", f"{base_filename}.zip", f"{base_filename}.enc", base_filename]
    
    cloud_base_folder = get_config_service('cloud_base_folder', 'SYSBACKUPMANAGER')
    server_folder = backup.server.name.replace(' ', '_') if backup.server else "Unknown_Server"
    # MODIFICADO: Mantém o mapeamento normativo na verificação de existência
    environment_folder = _resolve_environment_folder(backup.server)
    date_folder = backup.created_at.strftime('%Y-%m-%d')
    possible_keys = []
    for fname in possible_filenames:
        possible_keys.append(f"{cloud_base_folder}/{environment_folder}/{server_folder}/{date_folder}/{fname}")
        possible_keys.append(f"{server_folder}/{date_folder}/{fname}")
        possible_keys.append(fname)
    try:
        if provider == 'HUAWEI':
            access_key = storage.access_key
            secret_key = storage.get_secret_key()
            endpoint_url = storage.endpoint_url
            sanitized_endpoint = endpoint_url.replace('obs://', '').replace('http://', '').replace('https://', '').strip('/')
            
            temp_dir = '/tmp'
            os.makedirs(temp_dir, exist_ok=True)
            config_path = os.path.join(temp_dir, f'obsutil_chk_{uuid4()}.conf')
            obs_env = os.environ.copy()
            obs_env['TZ'] = 'UTC'
            try:
                try:
                    with open(config_path, 'w'):
                        pass
                except Exception:
                    pass
                subprocess.run(['obsutil', 'config', '-i', access_key, '-k', secret_key, '-e', f"https://{sanitized_endpoint}", '-config', config_path], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=obs_env)
                for key in possible_keys:
                    obs_path = f"obs://{bucket_name}/{key}"
                    result = subprocess.run(['obsutil', 'stat', obs_path, '-config', config_path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=obs_env)
                    if result.returncode == 0: return True, f"Confirmado: {key}"
                return False, "Arquivo não encontrado na Huawei Cloud"
            finally:
                if os.path.exists(config_path): os.remove(config_path)
        elif provider in ['AWS', 'S3', 'MINIO', 'GOOGLE', 'AZURE']:
            import boto3
            from botocore.exceptions import ClientError
            s3_kwargs = {'aws_access_key_id': storage.access_key, 'aws_secret_access_key': storage.get_secret_key()}
            if storage.endpoint_url: s3_kwargs['endpoint_url'] = storage.endpoint_url
            if storage.region: s3_kwargs['region_name'] = storage.region
            s3 = boto3.client('s3', **s3_kwargs)
            for key in possible_keys:
                try:
                    s3.head_object(Bucket=bucket_name, Key=key)
                    return True, f"Confirmado: {key}"
                except ClientError:
                    continue
            return False, "Arquivo não encontrado no S3"
        return False, f"Provedor {provider} não suportado para validação."
    except Exception as e:
        return False, f"Erro técnico na validação: {str(e)}"

def apply_cloud_lifecycle_policy(storage, rules):
    provider = storage.provider.upper()
    bucket_name = storage.bucket_name
    ia_days = rules.get('ia_days')
    archive_days = rules.get('archive_days')
    if not ia_days and not archive_days:
        return False, "Nenhuma regra definida."
    try:
        if provider == 'HUAWEI':
            xml_content = f"<LifecycleConfiguration>\n<Rule>\n<ID>FinOps_Optimization_{int(time.time())}</ID>\n<Prefix></Prefix>\n<Status>Enabled</Status>"
            if ia_days: xml_content += f"\n<Transition>\n<Days>{ia_days}</Days>\n<StorageClass>WARM</StorageClass>\n</Transition>"
            if archive_days: xml_content += f"\n<Transition>\n<Days>{archive_days}</Days>\n<StorageClass>COLD</StorageClass>\n</Transition>"
            xml_content += "\n</Rule>\n</LifecycleConfiguration>"
            
            temp_dir = '/tmp'
            os.makedirs(temp_dir, exist_ok=True)
            config_path = os.path.join(temp_dir, f'obsutil_life_{uuid4()}.xml')
            auth_config_path = os.path.join(temp_dir, f'obsutil_auth_{uuid4()}.conf')
            try:
                with open(config_path, 'w') as f: f.write(xml_content.strip())
                access_key = storage.access_key
                secret_key = storage.get_secret_key()
                endpoint_url = storage.endpoint_url
                sanitized_endpoint = endpoint_url.replace('obs://', '').replace('http://', '').replace('https://', '').strip('/')
                obs_env = os.environ.copy()
                obs_env['TZ'] = 'UTC'
                try:
                    with open(auth_config_path, 'w'):
                        pass
                except Exception:
                    pass
                subprocess.run(['obsutil', 'config', '-i', access_key, '-k', secret_key, '-e', f"https://{sanitized_endpoint}", '-config', auth_config_path], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=obs_env)
                cmd = ['obsutil', 'lifecycle', 'set', f'obs://{bucket_name}', config_path, '-config', auth_config_path]
                process = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=obs_env)
                if process.returncode != 0: raise Exception(f"Erro obsutil: {process.stderr or process.stdout}")
            finally:
                if os.path.exists(config_path): os.remove(config_path)
                if os.path.exists(auth_config_path): os.remove(auth_config_path)
        elif provider in ['AWS', 'S3', 'MINIO', 'GOOGLE', 'AZURE']:
            import boto3
            s3_kwargs = {'aws_access_key_id': storage.access_key, 'aws_secret_access_key': storage.get_secret_key()}
            if storage.endpoint_url: s3_kwargs['endpoint_url'] = storage.endpoint_url
            if storage.region: s3_kwargs['region_name'] = storage.region
            s3 = boto3.client('s3', **s3_kwargs)
            transitions = []
            if ia_days: transitions.append({'Days': int(ia_days), 'StorageClass': 'STANDARD_IA'})
            if archive_days: transitions.append({'Days': int(archive_days), 'StorageClass': 'GLACIER'})
            lifecycle_config = { 'Rules': [ { 'ID': f'FinOps_Optimization_{int(time.time())}', 'Prefix': '', 'Status': 'Enabled', 'Transitions': transitions } ] }
            s3.put_bucket_lifecycle_configuration(Bucket=bucket_name, LifecycleConfiguration=lifecycle_config)
        return True, "Política de ciclo de vida aplicada com sucesso."
    except Exception as e:
        return False, f"Erro ao aplicar política: {str(e)}"

def run_auto_finops_optimization(app):
    threshold = int(get_config_service('finops_savings_threshold', 20))
    if get_config_service('finops_auto_enabled', 'False') != 'True':
        return
    with app.app_context():
        admin_user = User.query.join(User.roles).filter(Role.name == 'Administrator').first()
        user_id = admin_user.id if admin_user else 1
        storages = CloudStorage.query.filter_by(is_active=True).all()
        client = get_ai_client_service()
        if not client: return
        for storage in storages:
            try:
                backups = Backup.query.filter_by(cloud_storage_id=storage.id, status='Success').all()
                if not backups: continue
                total_size = sum(b.size_bytes or 0 for b in backups)
                now = dt.utcnow()
                age_distribution = { '< 30 days': {'count': 0, 'size': 0}, '30-90 days': {'count': 0, 'size': 0}, '> 90 days': {'count': 0, 'size': 0} }
                for b in backups:
                    age_days = (now - b.created_at).days
                    size = b.size_bytes or 0
                    if age_days < 30:
                        age_distribution['< 30 days']['count'] += 1
                        age_distribution['< 30 days']['size'] += size
                    elif age_days <= 90:
                        age_distribution['30-90 days']['count'] += 1
                        age_distribution['30-90 days']['size'] += size
                    else:
                        age_distribution['> 90 days']['count'] += 1
                        age_distribution['> 90 days']['size'] += size
                prompt = f"""
                Atue como um Especialista em FinOps. Analise o uso do bucket '{storage.bucket_name}' ({storage.provider}).
                DADOS:
                - Total: {len(backups)} arquivos, {total_size/1024/1024:.2f} MB.
                - < 30 dias: {age_distribution['< 30 days']['count']} arqs ({age_distribution['< 30 days']['size']/1024/1024:.2f} MB)
                - 30-90 dias: {age_distribution['30-90 days']['count']} arqs ({age_distribution['30-90 days']['size']/1024/1024:.2f} MB)
                - > 90 dias: {age_distribution['> 90 days']['count']} arqs ({age_distribution['> 90 days']['size']/1024/1024:.2f} MB)
                TAREFA: Calcule a economia potencial (%) movendo arquivos > 30 dias para IA e > 90 para Glacier. Retorne APENAS um JSON:
                {{ "savings_percent": <numero>, "ia_days": 30, "archive_days": 90, "reason": "..." }}
                """
                response_text = ""
                if isinstance(client, genai.Client) if genai else False:
                    response = client.models.generate_content(model='gemini-2.0-flash', contents=prompt)
                    response_text = response.text
                else:
                    deployment = get_config_service('azure_deployment', os.environ.get('AZURE_OPENAI_DEPLOYMENT'))
                    response = client.chat.completions.create(model=deployment, messages=[{"role": "user", "content": prompt}])
                    response_text = response.choices[0].message.content
                json_match = re.search(r'\{[\s\S]*\}', response_text)
                if json_match:
                    data = json.loads(json_match.group(0))
                    savings = data.get('savings_percent', 0)
                    if savings >= threshold:
                        success, msg = apply_cloud_lifecycle_policy(storage, data)
                        if success:
                            audit = AuditLog(user_id=user_id, action='auto_finops_apply', target_type='CloudStorage', target_id=storage.id, details={'savings': savings, 'policy': data, 'msg': msg})
                            db.session.add(audit)
                            db.session.commit()
                            print(f"FinOps Auto: Política aplicada em {storage.name} (Economia: {savings}%)")
            except Exception as e:
                print(f"Erro FinOps Auto em {storage.name}: {e}")

def sync_restic_repo_to_cloud(storage_id, log_callback=print):
    storage = CloudStorage.query.get(storage_id)
    if not storage:
        raise Exception("Storage não encontrado.")
    base_backup_dir = get_config_service('local_backup_path', '/app/backups')
    repo_path = os.path.join(base_backup_dir, 'restic_repo')
    if not os.path.exists(repo_path):
        log_callback("Repositório Restic local não existe. Nada a sincronizar.")
        return
    log_callback(f"Iniciando sincronização do repositório Restic para {storage.name}...")
    for root, dirs, files in os.walk(repo_path):
        for file in files:
            pass

def test_cloud_connection(storage):
    """Testa a conectividade com o bucket na nuvem antes de salvar o registro."""
    try:
        provider = (storage.provider or '').upper()
        bucket_name = (storage.bucket_name or '').strip()
        access_key = (storage.access_key or '').strip()
        secret_key = (storage.get_secret_key() or '').strip()
        endpoint_url = (storage.endpoint_url or '').strip()
        region = storage.region

        if provider == 'HUAWEI':
            missing = []
            if not access_key: missing.append("Access Key")
            if not secret_key: missing.append("Secret Key")
            if not endpoint_url: missing.append("Endpoint URL")
            
            if missing:
                fields_str = ", ".join(missing)
                return False, f"Configuração incompleta para Huawei Cloud. Faltando: {fields_str}"

            bucket_name = bucket_name.replace('obs://', '').strip('/')
            
            from uuid import uuid4
            temp_dir = '/tmp'
            os.makedirs(temp_dir, exist_ok=True)
            config_path = os.path.join(temp_dir, f'test_obs_{uuid4()}.conf')
            
            clean_endpoint = endpoint_url.replace('obs://', '').replace('http://', '').replace('https://', '').strip('/')
            
            if not clean_endpoint:
                return False, f"O Endpoint fornecido ('{endpoint_url}') é inválido após sanitização."

            if clean_endpoint == bucket_name:
                return False, f"Erro de Configuração: Você informou o nome do bucket ('{bucket_name}') no campo Endpoint URL. O Endpoint da Huawei geralmente segue o padrão: obs.sua-regiao.myhuaweicloud.com"

            final_endpoint = f"https://{clean_endpoint}"
            obs_env = os.environ.copy()
            obs_env['TZ'] = 'UTC'

            try:
                with open(config_path, 'w') as f:
                    pass

                subprocess.run(['obsutil', 'config', '-i', access_key, '-k', secret_key, '-e', final_endpoint, '-config', config_path], 
                               check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=obs_env)
                
                result = subprocess.run(['obsutil', 'ls', f'obs://{bucket_name}', '-config', config_path], 
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=obs_env)
                
                if os.path.exists(config_path): os.remove(config_path)
                if result.returncode == 0:
                    return True, "Conexão Huawei Cloud OK e Bucket acessível."
                else:
                    err = result.stderr.decode('utf-8', errors='ignore') if result.stderr else result.stdout.decode('utf-8', errors='ignore')
                    return False, err
            except subprocess.CalledProcessError as e:
                if os.path.exists(config_path): os.remove(config_path)
                out_msg = e.stdout.decode('utf-8', errors='ignore') if e.stdout else ""
                err_msg = e.stderr.decode('utf-8', errors='ignore') if e.stderr else (out_msg if out_msg else str(e))
                return False, f"Falha na configuração do obsutil (Verifique o Endpoint): {err_msg}"
        
        else:
            import boto3
            from botocore.config import Config
            s3_kwargs = {'aws_access_key_id': access_key, 'aws_secret_access_key': secret_key, 'config': Config(connect_timeout=5, retries={'max_attempts': 0})}
            if endpoint_url: s3_kwargs['endpoint_url'] = endpoint_url if endpoint_url.startswith('http') else f"https://{endpoint_url}"
            if region: s3_kwargs['region_name'] = region
            
            s3 = boto3.client('s3', **s3_kwargs)
            s3.head_bucket(Bucket=bucket_name)
            return True, "Conexão S3 OK e Bucket acessível."
            
    except Exception as e:
        return False, str(e)

def validate_backup_on_cloud(backup):
    """Wrapper para a função check_cloud_file_exists usada nas rotas."""
    return check_cloud_file_exists(backup)
