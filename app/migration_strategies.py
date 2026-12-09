import json
import os
import ipaddress
from datetime import datetime as dt, timedelta, timezone

from flask import current_app

try:
    import sqlalchemy
    from sqlalchemy import create_engine, inspect, MetaData, Table, select, text
    from sqlalchemy.exc import IntegrityError
except ImportError:
    sqlalchemy = None

try:
    from google import genai
except ImportError:
    genai = None

class HeterogeneousMigrationStrategy:
    """
    Estratégia para migração de dados entre SGBDs heterogêneos (ex: SQL Server -> PostgreSQL).
    Utiliza SQLAlchemy para abstração de tipos e schema (Schema Mapping).
    """
    def __init__(self, source_conn_str, dest_conn_str):
        if not sqlalchemy:
            raise Exception("A biblioteca 'SQLAlchemy' não está instalada. Necessária para migração heterogênea.")
        
        self.source_engine = create_engine(source_conn_str)
        self.dest_engine = create_engine(dest_conn_str)
        self.metadata = MetaData()

    def get_source_tables(self, schema=None):
        """Lista tabelas da origem."""
        inspector = inspect(self.source_engine)
        return inspector.get_table_names(schema=schema)

    def analyze_structure(self, schema=None):
        """
        Analisa a estrutura do banco de origem e propõe o mapeamento para o destino (PostgreSQL).
        Retorna uma lista de objetos compatível com a árvore de comparação do frontend.
        """
        inspector = inspect(self.source_engine)
        table_names = inspector.get_table_names(schema=schema)
        
        analysis_result = []
        
        # Importa dialeto do Postgres para simular a conversão de tipos
        from sqlalchemy.dialects import postgresql
        
        for table_name in table_names:
            dest_table_name = table_name.lower()
            columns_analysis = []
            
            try:
                columns = inspector.get_columns(table_name, schema=schema)
                for col in columns:
                    col_name = col['name']
                    source_type = col['type']
                    
                    # Tenta compilar o tipo para o dialeto de destino (PostgreSQL)
                    try:
                        dest_type_str = str(source_type.compile(dialect=postgresql.dialect()))
                    except:
                        # Fallback para representação genérica se a compilação falhar
                        dest_type_str = str(source_type)

                    src_type_str = str(source_type)
                    
                    # Lógica de Status e Avisos
                    status = "Match"
                    warning = False
                    warning_msg = ""
                    
                    if src_type_str.upper() != dest_type_str.upper():
                        status = "Convert"
                        # Exemplo: Aviso para tipos que podem perder precisão ou comportar-se diferente
                        if "FLOAT" in src_type_str.upper() and "NUMERIC" in dest_type_str.upper():
                             warning = True
                             warning_msg = "Conversão de ponto flutuante para numérico exato."

                    columns_analysis.append({
                        "name": col_name,
                        "type": src_type_str,
                        "dest_name": col_name.lower(),
                        "dest_type": dest_type_str,
                        "status": status,
                        "warning": warning,
                        "warning_msg": warning_msg
                    })

                analysis_result.append({
                    "name": table_name,
                    "type": "table",
                    "dest_name": dest_table_name,
                    "checked": True,
                    "status": "Auto-Rename" if table_name != dest_table_name else "Match",
                    "columns": columns_analysis
                })
            except Exception as e:
                current_app.logger.error(f"Erro ao analisar tabela {table_name}: {e}")
                
        return analysis_result

    def analyze_table_with_ai(self, table_name, schema=None):
        """
        Usa IA para analisar a estrutura e uma amostra de dados da tabela,
        sugerindo tipos ideais para o destino e identificando necessidades de tratamento.
        """
        from .services import get_ai_client_service, get_config_service
        client = get_ai_client_service()
        if not client:
            return {"error": "IA não configurada no sistema."}

        # 1. Introspecção do Schema
        try:
            inspector = inspect(self.source_engine)
            columns = inspector.get_columns(table_name, schema=schema)
            col_defs = [{ 'name': c['name'], 'type': str(c['type']) } for c in columns]
        except Exception as e:
            return {"error": f"Erro ao ler schema: {e}"}
        
        # 2. Coleta de Amostra de Dados (5 linhas)
        try:
            t = Table(table_name, self.metadata, autoload_with=self.source_engine, schema=schema)
            with self.source_engine.connect() as conn:
                sample_data = conn.execute(select(t).limit(5)).fetchall()
                sample_rows = [dict(row._mapping) for row in sample_data]
                sample_json = json.dumps(sample_rows, default=str)
        except Exception as e:
            sample_json = f"Erro ao coletar amostra: {e}"

        # 3. Prompt para a IA
        prompt = f"""
        Atue como um Engenheiro de Dados Especialista em Migração (SQL Server/Oracle para PostgreSQL).
        
        TABELA: {table_name}
        SCHEMA ATUAL (Origem): {json.dumps(col_defs, indent=2)}
        AMOSTRA DE DADOS (5 linhas): {sample_json}
        
        TAREFA:
        1. Analise os tipos de dados originais e o conteúdo real da amostra.
        2. Sugira o tipo de dados PostgreSQL mais adequado e eficiente para cada coluna.
        3. Identifique colunas que podem precisar de tratamento (ex: datas em string, JSON em texto, trim, encoding).
        
        SAÍDA ESPERADA (JSON puro):
        {{
            "columns": [
                {{ "name": "nome_coluna", "original_type": "VARCHAR", "suggested_type": "TEXT", "transformation_hint": "Nenhuma ou sugestão de cast/limpeza" }}
            ],
            "analysis_summary": "Resumo técnico da análise..."
        }}
        """
        
        try:
            if isinstance(client, genai.Client) if genai else False:
                response = client.models.generate_content(model='gemini-2.0-flash', contents=prompt)
                text = response.text
            else:
                deployment = get_config_service('azure_deployment', os.environ.get('AZURE_OPENAI_DEPLOYMENT'))
                response = client.chat.completions.create(model=deployment, messages=[{"role": "user", "content": prompt}])
                text = response.choices[0].message.content
            
            # Limpeza do bloco de código Markdown se presente
            if "```json" in text:
                text = text.split("```json")[1].split("```")[0]
            elif "```" in text:
                text = text.split("```")[1].split("```")[0]
            
            return json.loads(text.strip())
        except Exception as e:
            return {"error": f"Erro na análise de IA: {e}"}

    def _translate_type(self, type_obj):
        """
        Traduz tipos complexos ou específicos do PostgreSQL para tipos genéricos compatíveis com SQL Server.
        """
        from sqlalchemy.dialects import postgresql, mssql
        from sqlalchemy import types as sqltypes

        # Mapeamento de tipos JSON/JSONB/HSTORE -> NVARCHAR(MAX) (Compatibilidade com SQL Server antigo)
        json_types = [postgresql.JSON, postgresql.JSONB]
        if hasattr(postgresql, 'HSTORE'):
            json_types.append(postgresql.HSTORE)

        # Verifica por instância ou nome da classe (para robustez com HSTORE)
        if isinstance(type_obj, tuple(json_types)) or type_obj.__class__.__name__ == 'HSTORE':
            return sqltypes.NVARCHAR(None)
        
        # UUID -> Uuid Genérico (ou String se Uuid não existir na versão do SA)
        if isinstance(type_obj, postgresql.UUID):
            if hasattr(sqltypes, 'Uuid'):
                return sqltypes.Uuid()
            return sqltypes.String(36)
            
        # Arrays -> JSON (Persiste a lista como array JSON, já que SQL Server não tem array nativo)
        if isinstance(type_obj, postgresql.ARRAY):
            return sqltypes.JSON()
            
        # Tipos de Rede -> String
        if isinstance(type_obj, (postgresql.INET, postgresql.CIDR, postgresql.MACADDR)):
            return sqltypes.String(50)
            
        # Tipos Geométricos -> Text (Preserva representação textual completa ex: '((x1,y1),...)')
        geo_types = []
        for t_name in ['POINT', 'LINE', 'LSEG', 'BOX', 'PATH', 'POLYGON', 'CIRCLE']:
            if hasattr(postgresql, t_name):
                geo_types.append(getattr(postgresql, t_name))
        
        if (geo_types and isinstance(type_obj, tuple(geo_types))) or \
           type_obj.__class__.__name__ in ['POINT', 'LINE', 'LSEG', 'BOX', 'PATH', 'POLYGON', 'CIRCLE']:
            return sqltypes.Text()

        # Bytea -> LargeBinary (VARBINARY(MAX))
        if isinstance(type_obj, postgresql.BYTEA):
            return sqltypes.LargeBinary()

        # INTERVAL -> String (SQL Server não tem tipo nativo de intervalo compatível diretamente)
        interval_types = [sqltypes.Interval]
        if hasattr(postgresql, 'INTERVAL'):
            interval_types.append(postgresql.INTERVAL)
            
        if isinstance(type_obj, tuple(interval_types)):
            return sqltypes.String(100)

        # BOOLEAN -> BIT (SQL Server)
        if isinstance(type_obj, (postgresql.BOOLEAN, sqltypes.Boolean)):
            return sqltypes.Boolean()

        # TIMESTAMPTZ/TIMESTAMP -> DateTime (Naive)
        # Mapeia TIMESTAMP para DATETIME2 no SQL Server, pois 'TIMESTAMP' no SQL Server é rowversion (binário).
        if isinstance(type_obj, (postgresql.TIMESTAMP, sqltypes.TIMESTAMP)):
            return sqltypes.DateTime(timezone=False)

        # NullType (Tipos não reconhecidos na reflexão) -> Text (Melhor esforço para evitar erro de DDL)
        if isinstance(type_obj, sqltypes.NullType):
            return sqltypes.Text()

        # --- SQL SERVER -> POSTGRESQL (Lógica Inversa) ---
        # NVARCHAR/NCHAR -> Unicode (Postgres TEXT/VARCHAR)
        if isinstance(type_obj, (mssql.NVARCHAR, mssql.NCHAR, sqltypes.NVARCHAR, sqltypes.NCHAR)):
            return sqltypes.Unicode(length=type_obj.length)
            
        # VARCHAR/CHAR -> String
        if isinstance(type_obj, (mssql.VARCHAR, mssql.CHAR)):
            return sqltypes.String(length=type_obj.length)

        # BIT -> Boolean
        if isinstance(type_obj, mssql.BIT):
            return sqltypes.Boolean()
            
        # TINYINT -> SmallInteger (Postgres não tem TINYINT nativo)
        if isinstance(type_obj, mssql.TINYINT):
            return sqltypes.SmallInteger()
            
        # DATETIME/DATETIME2/SMALLDATETIME -> DateTime
        if isinstance(type_obj, (mssql.DATETIME, mssql.DATETIME2, mssql.SMALLDATETIME)):
            return sqltypes.DateTime(timezone=False)
            
        # DATETIMEOFFSET -> DateTime (Aware)
        if isinstance(type_obj, mssql.DATETIMEOFFSET):
            return sqltypes.DateTime(timezone=True)

        # MONEY/SMALLMONEY -> Numeric
        if isinstance(type_obj, (mssql.MONEY, mssql.SMALLMONEY)):
            return sqltypes.Numeric(19, 4)
            
        # NTEXT/TEXT/XML -> Text
        if isinstance(type_obj, (mssql.NTEXT, mssql.TEXT, mssql.XML)):
            return sqltypes.Text()
        
        # VARBINARY/BINARY/IMAGE/TIMESTAMP -> LargeBinary (Bytea)
        # Nota: mssql.TIMESTAMP é rowversion (binário), não data/hora.
        if isinstance(type_obj, (mssql.VARBINARY, mssql.BINARY, mssql.IMAGE, mssql.TIMESTAMP)) or \
           (type_obj.__class__.__name__ == 'TIMESTAMP' and not hasattr(type_obj, 'timezone')):
            return sqltypes.LargeBinary()
            
        # DATE -> Date
        if isinstance(type_obj, mssql.DATE):
            return sqltypes.Date()
            
        # TIME -> Time
        if isinstance(type_obj, mssql.TIME):
            return sqltypes.Time()
            
        # UNIQUEIDENTIFIER -> UUID
        if isinstance(type_obj, mssql.UNIQUEIDENTIFIER):
             if hasattr(sqltypes, 'Uuid'):
                return sqltypes.Uuid()
             return sqltypes.String(36)

        return type_obj

    def _parse_sql_type(self, type_str):
        """Converte string de tipo SQL (sugerido pela IA) para objeto SQLAlchemy."""
        from sqlalchemy import types as sqltypes
        type_str = str(type_str).upper().strip()
        
        # Extrai parâmetros (length, precision, scale)
        params = []
        if '(' in type_str and type_str.endswith(')'):
            try:
                base_type = type_str.split('(')[0].strip()
                param_str = type_str.split('(')[1][:-1]
                params = [int(p.strip()) for p in param_str.split(',')]
                type_str = base_type
            except: pass

        # Mapeamento de Strings para Tipos SQLAlchemy
        if type_str in ['VARCHAR', 'NVARCHAR', 'CHAR', 'NCHAR', 'STRING']:
            return sqltypes.String(length=params[0] if params else None)
        if type_str == 'TEXT': return sqltypes.Text()
        if type_str in ['INT', 'INTEGER']: return sqltypes.Integer()
        if type_str == 'BIGINT': return sqltypes.BigInteger()
        if type_str == 'SMALLINT': return sqltypes.SmallInteger()
        if type_str == 'TINYINT': return sqltypes.SmallInteger()
        if type_str in ['BOOL', 'BOOLEAN', 'BIT']: return sqltypes.Boolean()
        if type_str == 'DATE': return sqltypes.Date()
        if type_str in ['DATETIME', 'TIMESTAMP', 'TIMESTAMP WITHOUT TIME ZONE']: return sqltypes.DateTime(timezone=False)
        if type_str in ['TIMESTAMPTZ', 'TIMESTAMP WITH TIME ZONE']: return sqltypes.DateTime(timezone=True)
        if type_str in ['DECIMAL', 'NUMERIC']: 
            return sqltypes.Numeric(precision=params[0] if len(params)>0 else None, scale=params[1] if len(params)>1 else None)
        if type_str in ['FLOAT', 'REAL', 'DOUBLE']: return sqltypes.Float()
        if type_str in ['JSON', 'JSONB']: return sqltypes.JSON()
        if type_str == 'UUID': return sqltypes.Uuid() if hasattr(sqltypes, 'Uuid') else sqltypes.String(36)
        if type_str in ['BYTEA', 'BLOB', 'VARBINARY', 'BINARY', 'IMAGE']: return sqltypes.LargeBinary()
        
        return sqltypes.Text() # Fallback seguro

    def _reset_postgres_sequences(self, table_name, schema, conn):
        """Reseta as sequências de colunas IDENTITY/SERIAL no PostgreSQL após inserção manual de IDs."""
        try:
            search_schema = schema or 'public'
            # Busca colunas que possuem sequência associada
            query = text("""
                SELECT column_name 
                FROM information_schema.columns 
                WHERE table_name = :table 
                AND table_schema = :schema
                AND (column_default LIKE 'nextval%' OR is_identity = 'YES')
            """)
            cols = conn.execute(query, {"table": table_name, "schema": search_schema}).fetchall()
            
            full_table_name = f'"{schema}"."{table_name}"' if schema else f'"{table_name}"'
            seq_arg = f"{schema}.{table_name}" if schema else table_name

            for row in cols:
                col = row[0]
                # Atualiza a sequência para o MAX(id) atual
                sql = text(f"""SELECT setval(pg_get_serial_sequence(:seq_arg, :col), COALESCE((SELECT MAX("{col}") FROM {full_table_name}), 1), true)""")
                conn.execute(sql, {"seq_arg": seq_arg, "col": col})
                conn.commit()
        except Exception:
            pass # Ignora erros se a tabela não tiver sequência ou permissão

    def migrate_table(self, table_name, dest_table_name=None, schema=None, dest_schema=None, chunk_size=1000, log_callback=print, convert_empty_to_null=False, truncate_dest=False, column_mapping=None, ignore_duplicates=False, type_mapping=None):
        """
        Migra a estrutura e os dados de uma tabela.
        Realiza mapeamento automático de tipos via SQLAlchemy.
        """
        if not dest_table_name:
            dest_table_name = table_name.lower() # PostgreSQL convention

        log_callback(f"Iniciando migração heterogênea: {table_name} -> {dest_table_name}")

        # 1. Introspecção (Ler Schema Origem)
        try:
            # autoload_with carrega as colunas e tipos do banco de origem
            source_table = Table(table_name, self.metadata, autoload_with=self.source_engine, schema=schema)
        except Exception as e:
            raise Exception(f"Erro ao ler schema da tabela {table_name}: {e}")

        # 2. Definição do Schema Destino (Mapeamento)
        dest_metadata = MetaData()
        dest_table = None

        # Tenta refletir a tabela de destino se ela já existir (Schema-on-Read)
        try:
            inspector = inspect(self.dest_engine)
            if inspector.has_table(dest_table_name, schema=dest_schema):
                log_callback(f"Tabela '{dest_table_name}' detectada no destino. Usando estrutura existente.")
                dest_table = Table(dest_table_name, dest_metadata, autoload_with=self.dest_engine, schema=dest_schema)
        except Exception as e:
            log_callback(f"Aviso: Falha ao verificar tabela no destino: {e}")

        # Se não existe, define baseada na origem (Comportamento padrão)
        if dest_table is None:
            dest_table = Table(dest_table_name, dest_metadata, schema=dest_schema)
            for col in source_table.columns:
                new_col = col.copy()
                
                if column_mapping and col.name in column_mapping:
                    new_col.name = column_mapping[col.name]
                    new_col.key = column_mapping[col.name]

                new_col.foreign_keys = set() 
                new_col.collation = None
                
                if type_mapping and col.name in type_mapping:
                    new_col.type = self._parse_sql_type(type_mapping[col.name])
                    log_callback(f"   - Aplicando tipo IA para '{col.name}': {type_mapping[col.name]}")
                else:
                    new_col.type = self._translate_type(col.type)
                
                if new_col.server_default and hasattr(new_col.server_default, 'arg'):
                    default_text = str(new_col.server_default.arg).lower()
                    if '::' in default_text:
                        new_col.server_default = None
                    elif default_text == 'true':
                        new_col.server_default = text('1')
                    elif default_text == 'false':
                        new_col.server_default = text('0')
                    elif 'uuid_generate_v4()' in default_text:
                        new_col.server_default = text('NEWID()')
                    elif 'newid()' in default_text:
                        new_col.server_default = text('gen_random_uuid()')
                    elif 'getdate()' in default_text:
                        new_col.server_default = text('CURRENT_TIMESTAMP')
                    
                if hasattr(new_col, 'computed') and new_col.computed is not None:
                    new_col.computed = None

                dest_table.append_column(new_col)

            for idx in source_table.indexes:
                try:
                    idx_columns = []
                    for col in idx.columns:
                        if hasattr(col, 'name') and col.name in dest_table.c:
                            idx_columns.append(dest_table.c[col.name])
                    
                    if idx_columns:
                        sqlalchemy.Index(f"idx_{dest_table_name}_{idx.name}"[:120], *idx_columns, unique=idx.unique)
                except Exception as e:
                    log_callback(f"Aviso: Falha ao recriar índice {getattr(idx, 'name', 'N/A')}: {e}")

            # 3. Criação da Tabela no Destino
            try:
                dest_table.create(self.dest_engine, checkfirst=True)
                log_callback(f"Tabela {dest_table_name} criada/verificada no destino.")
            except Exception as e:
                raise Exception(f"Erro ao criar tabela no destino: {e}")

        # 4. Truncate (Opcional)
        if truncate_dest:
            try:
                log_callback(f"Limpando tabela de destino {dest_table_name}...")
                with self.dest_engine.connect() as conn:
                    conn.execute(dest_table.delete())
                    conn.commit()
            except Exception as e:
                log_callback(f"Aviso: Falha ao limpar tabela destino: {e}")

        dest_column_names = set(c.name for c in dest_table.columns)

        # 4. Migração de Dados (Streaming)
        import sqlalchemy.types as sqltypes
        row_size_estimate = 0
        for col in dest_table.columns:
            if isinstance(col.type, (sqltypes.LargeBinary, sqltypes.Text, sqltypes.JSON)):
                row_size_estimate += 100000
            elif isinstance(col.type, sqltypes.String):
                row_size_estimate += getattr(col.type, 'length', 255) or 255
            else:
                row_size_estimate += 8
        if row_size_estimate == 0: row_size_estimate = 100
        
        target_memory_bytes = 50 * 1024 * 1024
        dynamic_chunk_size = max(100, min(20000, target_memory_bytes // row_size_estimate))
        
        log_callback(f"Transferindo dados de {table_name} (Lotes dinâmicos de {dynamic_chunk_size} linhas)...")
        total_rows = 0
        
        with self.source_engine.connect() as src_conn, self.dest_engine.connect() as dst_conn:
            query = select(source_table)
            result_proxy = src_conn.execution_options(stream_results=True).execute(query)
            
            while True:
                batch = result_proxy.fetchmany(dynamic_chunk_size)
                if not batch:
                    break
                
                data = []
                for row in batch:
                    row_dict = dict(row._mapping)
                    
                    if column_mapping:
                        mapped_row = {}
                        for k, v in row_dict.items():
                            mapped_row[column_mapping.get(k, k)] = v
                        row_dict = mapped_row

                    row_dict = {k: v for k, v in row_dict.items() if k in dest_column_names}

                    for key, val in row_dict.items():
                        if isinstance(val, dt) and val.tzinfo is not None:
                            row_dict[key] = val.astimezone(timezone.utc).replace(tzinfo=None)
                        if isinstance(val, timedelta):
                            row_dict[key] = str(val)
                        if isinstance(val, (ipaddress.IPv4Address, ipaddress.IPv6Address, ipaddress.IPv4Network, ipaddress.IPv6Network, ipaddress.IPv4Interface, ipaddress.IPv6Interface)):
                            row_dict[key] = str(val)
                        if isinstance(val, (dict, list)):
                            row_dict[key] = json.dumps(val, default=str)
                        if isinstance(val, bool):
                            row_dict[key] = 1 if val else 0
                        if convert_empty_to_null and isinstance(val, str) and val == "":
                            row_dict[key] = None
                    data.append(row_dict)
                
                try:
                    dst_conn.execute(dest_table.insert(), data)
                    dst_conn.commit()
                except IntegrityError as e:
                    dst_conn.rollback()
                    err_msg = str(e).lower()
                    is_duplicate = "unique" in err_msg or "duplicate" in err_msg or "23505" in err_msg or "2627" in err_msg
                    
                    if ignore_duplicates or is_duplicate:
                        if not ignore_duplicates:
                            log_callback(f"Aviso: Registros duplicados detectados. Alternando para modo de inserção segura (Ignorar Duplicatas).")
                        
                        for row in data:
                            try:
                                dst_conn.execute(dest_table.insert(), [row])
                                dst_conn.commit()
                            except IntegrityError:
                                dst_conn.rollback()
                            except Exception as row_e:
                                dst_conn.rollback()
                                raise row_e
                    else:
                        raise e
                
                total_rows += len(batch)
                if total_rows % (chunk_size * 10) == 0:
                    log_callback(f" - {total_rows} registros migrados...")

        log_callback(f"Migração de {table_name} concluída. Total: {total_rows} registros.")
        
        if self.dest_engine.dialect.name == 'postgresql':
            try:
                with self.dest_engine.connect() as conn:
                    self._reset_postgres_sequences(dest_table_name, dest_schema, conn)
            except Exception as e:
                log_callback(f"Aviso: Falha ao resetar sequências: {e}")

        self.verify_migration(table_name, dest_table_name, schema, dest_schema, log_callback)
        
        return total_rows

    def _validate_postgres_sequences(self, table_name, schema, conn, log_callback):
        """Valida se as sequências estão sincronizadas com o MAX(ID) da tabela."""
        try:
            # Configura um timeout curto para evitar travar processos concorrentes se houver lock
            try:
                conn.execute(text("SET lock_timeout = '3s'"))
            except Exception:
                pass

            search_schema = schema or 'public'
            full_table_name = f'"{schema}"."{table_name}"' if schema else f'"{table_name}"'
            table_arg = f"{schema}.{table_name}" if schema else table_name

            query = text("""
                SELECT column_name 
                FROM information_schema.columns 
                WHERE table_name = :table 
                AND table_schema = :schema
                AND (column_default LIKE 'nextval%' OR is_identity = 'YES')
            """)
            cols = conn.execute(query, {"table": table_name, "schema": search_schema}).fetchall()

            for row in cols:
                col_name = row[0]
                seq_name = conn.scalar(text("SELECT pg_get_serial_sequence(:table, :col)"), {"table": table_arg, "col": col_name})
                
                if not seq_name: continue
                
                max_id = conn.scalar(text(f'SELECT MAX("{col_name}") FROM {full_table_name}'))
                if max_id is None: max_id = 0
                
                # Obtém o valor atual da sequência usando a forma mais performática e sem lock
                try:
                    seq_val = conn.scalar(text("SELECT pg_sequence_last_value(:seq_name)"), {"seq_name": seq_name})
                    if seq_val is None:
                        # Fallback se a sequência nunca tiver sido chamada (retorna NULL em pg_sequence_last_value)
                        seq_val = conn.scalar(text(f"SELECT last_value FROM {seq_name}"))
                    if seq_val < max_id:
                        log_callback(f"❌ ERRO CRÍTICO DE SEQUÊNCIA: {col_name} (Seq: {seq_val}) < MAX(ID) ({max_id}). Novos inserts falharão!")
                    else:
                        log_callback(f"✅ Sequência {col_name} validada: {seq_val} >= {max_id}")
                except Exception as e:
                    log_callback(f"⚠️ Não foi possível ler a sequência {seq_name}: {e}")

        except Exception as e:
            log_callback(f"Erro na validação de sequências: {e}")

    def verify_migration(self, table_name, dest_table_name=None, schema=None, dest_schema=None, log_callback=print):
        """Verifica a integridade da migração comparando contagem de linhas."""
        if not dest_table_name:
            dest_table_name = table_name.lower()

        log_callback(f"--- Verificando integridade: {table_name} -> {dest_table_name} ---")

        try:
            source_table = Table(table_name, self.metadata, autoload_with=self.source_engine, schema=schema)
            dest_metadata = MetaData()
            dest_table = Table(dest_table_name, dest_metadata, autoload_with=self.dest_engine, schema=dest_schema)

            with self.source_engine.connect() as src_conn:
                src_count = src_conn.scalar(select(sqlalchemy.func.count()).select_from(source_table))
            
            with self.dest_engine.connect() as dst_conn:
                dst_count = dst_conn.scalar(select(sqlalchemy.func.count()).select_from(dest_table))

            log_callback(f"Origem: {src_count} linhas | Destino: {dst_count} linhas")
            
            if src_count != dst_count:
                if table_name in ['logs', 'audit_logs'] and abs(src_count - dst_count) < 50:
                    log_callback(f"⚠️ Divergência aceitável em '{table_name}' ({src_count} vs {dst_count}). Tabela ativa durante a migração.")
                else:
                    log_callback("❌ AVISO: Divergência na contagem de linhas! Verifique se houve erros de inserção.")
            else:
                log_callback("✅ Contagem de linhas confere.")

            if self.dest_engine.dialect.name == 'postgresql':
                with self.dest_engine.connect() as dst_conn:
                    self._validate_postgres_sequences(dest_table_name, dest_schema, dst_conn, log_callback)

        except Exception as e:
            log_callback(f"Aviso: Não foi possível executar a verificação automática: {e}")

    def _suggest_type_correction(self, type_str, dialect_name):
        """Sugere um tipo compatível quando o original falha na validação."""
        type_str = str(type_str).upper().strip()
        if dialect_name == 'postgresql':
            if 'TINYINT' in type_str: return 'SMALLINT'
            if 'DATETIME' in type_str: return 'TIMESTAMP'
            if 'NVARCHAR' in type_str: return type_str.replace('NVARCHAR', 'VARCHAR')
            if 'IMAGE' in type_str: return 'BYTEA'
            if 'BINARY' in type_str or 'VARBINARY' in type_str: return 'BYTEA'
            if 'MONEY' in type_str: return 'NUMERIC(19,4)'
        elif dialect_name == 'mssql':
            if 'JSON' in type_str: return 'NVARCHAR(MAX)'
            if 'BOOLEAN' in type_str or 'BOOL' in type_str: return 'BIT'
        return None

    def validate_ai_types(self, ai_type_mapping):
        """Valida se os tipos sugeridos pela IA são suportados pelo dialeto de destino."""
        validation_results = {}
        for col_name, type_str in ai_type_mapping.items():
            try:
                sa_type = self._parse_sql_type(type_str)
                try:
                    compiled_type = sa_type.compile(dialect=self.dest_engine.dialect)
                    validation_results[col_name] = {
                        "valid": True,
                        "original": type_str,
                        "compiled": str(compiled_type)
                    }
                except Exception as e:
                    corrected_type = self._suggest_type_correction(type_str, self.dest_engine.dialect.name)
                    if corrected_type:
                        try:
                            sa_type_corr = self._parse_sql_type(corrected_type)
                            compiled_corr = sa_type_corr.compile(dialect=self.dest_engine.dialect)
                            validation_results[col_name] = {
                                "valid": True,
                                "original": type_str,
                                "corrected": corrected_type,
                                "compiled": str(compiled_corr),
                                "note": "Correção automática aplicada."
                            }
                        except:
                            validation_results[col_name] = {"valid": False, "original": type_str, "error": f"Falha na correção ({corrected_type}): {e}"}
                    else:
                        validation_results[col_name] = {
                            "valid": False,
                            "original": type_str,
                            "error": f"Tipo não suportado no destino ({self.dest_engine.dialect.name}): {e}"
                        }
            except Exception as e:
                validation_results[col_name] = {
                    "valid": False,
                    "original": type_str,
                    "error": f"Erro de parser: {e}"
                }
        return validation_results