from flask import jsonify, request, current_app
from flask_login import login_required
from . import console_sql_bp
from app.models import Server

@console_sql_bp.route('/execute_sql', methods=['POST'])
@login_required
def execute_sql():
    data = request.get_json() or {}
    server_id = data.get('server_id')
    db_name = data.get('database_name')
    query = data.get('query')

    if not all([server_id, db_name, query]):
        return jsonify({'status': 'error', 'message': 'Faltam parâmetros (servidor, banco ou query).'}), 400

    server = Server.query.get(server_id)
    if not server:
        return jsonify({'status': 'error', 'message': 'Servidor não encontrado.'}), 404

    try:
        from sqlalchemy import create_engine
        from app.services import _get_sqlalchemy_uri
        
        uri = _get_sqlalchemy_uri(server, db_name)
        engine = create_engine(uri)
        
        with engine.begin() as conn:
            # Usa exec_driver_sql para executar SQL puro (evita falhas com ':' dentro da query)
            result = conn.exec_driver_sql(query)
            
            if result.returns_rows:
                columns = list(result.keys())
                # Converte os valores para string para evitar erros de serialização JSON (ex: UUID, datetime)
                rows = [[str(val) if val is not None else None for val in r] for r in result.fetchall()]
                
                return jsonify({
                    'status': 'success',
                    'columns': columns,
                    'rows': rows,
                    'row_count': len(rows)
                })
            else:
                return jsonify({
                    'status': 'success',
                    'columns': [],
                    'rows': [],
                    'row_count': result.rowcount
                })

    except Exception as e:
        return jsonify({'status': 'error', 'message': str(e)}), 400

@console_sql_bp.route('/generate_query', methods=['POST'])
@login_required
def generate_query():
    data = request.get_json() or {}
    server_id = data.get('server_id')
    db_name = data.get('db_name')
    schema_name = data.get('schema_name')
    table_name = data.get('table_name')
    action = data.get('action') # SELECT, INSERT, UPDATE, DELETE, COUNT
    
    if not all([server_id, db_name, table_name, action]):
        return jsonify({'status': 'error', 'message': 'Parâmetros incompletos para a geração.'}), 400
        
    server = Server.query.get(server_id)
    if not server:
        return jsonify({'status': 'error', 'message': 'Servidor não encontrado.'}), 404
        
    try:
        from app.query_strategies import QueryGeneratorFactory
        from app.services import _get_sqlalchemy_uri
        from sqlalchemy import create_engine, inspect

        db_type = getattr(server, 'db_type', 'postgres')
        generator = QueryGeneratorFactory.get_generator(db_type)

        col_names = []
        try:
            uri = _get_sqlalchemy_uri(server, db_name)
            engine = create_engine(uri)
            inspector = inspect(engine)
            columns = inspector.get_columns(table_name, schema=schema_name)
            col_names = [col['name'] for col in columns if 'name' in col]
        except Exception as insp_err:
            current_app.logger.warning(f"Aviso ao inspecionar colunas de {table_name}: {insp_err}")

        query = generator.generate(action, table_name, columns=col_names, schema=schema_name, limit=100)
        return jsonify({'status': 'success', 'query': query})
        
    except Exception as e:
        return jsonify({'status': 'error', 'message': f'Erro ao gerar query: {str(e)}'}), 400