from abc import ABC, abstractmethod

class QueryGeneratorStrategy(ABC):
    @abstractmethod
    def quote_identifier(self, name):
        """Retorna o identificador formatado de acordo com o dialeto do banco de dados."""
        pass

    def format_table_name(self, table_name, schema=None):
        """Formata o nome completo da tabela com schema caso informado."""
        t_clean = str(table_name or '').strip()
        s_clean = str(schema or '').strip()
        if s_clean:
            return f"{self.quote_identifier(s_clean)}.{self.quote_identifier(t_clean)}"
        return self.quote_identifier(t_clean)

    def _extract_column_names(self, columns):
        if not columns:
            return []
        res = []
        for c in columns:
            if isinstance(c, dict) and 'name' in c:
                res.append(str(c['name']).strip())
            elif isinstance(c, str) and c.strip():
                res.append(c.strip())
            elif c is not None:
                res.append(str(c).strip())
        return res

    @abstractmethod
    def generate_select(self, table_name, columns=None, schema=None, limit=100):
        pass

    def generate_insert(self, table_name, columns=None, schema=None):
        t_name = self.format_table_name(table_name, schema)
        col_names = self._extract_column_names(columns)
        if not col_names:
            return f"INSERT INTO {t_name} (...) VALUES (...);"
        cols_str = ", ".join([self.quote_identifier(c) for c in col_names])
        vals_str = ", ".join([f"'{c}_valor'" for c in col_names])
        return f"INSERT INTO {t_name} ({cols_str})\nVALUES ({vals_str});"

    def generate_update(self, table_name, columns=None, schema=None):
        t_name = self.format_table_name(table_name, schema)
        col_names = self._extract_column_names(columns)
        if not col_names:
            return f"UPDATE {t_name}\nSET ... = ...\nWHERE <condição>;"
        set_clause = ",\n    ".join([f"{self.quote_identifier(c)} = '{c}_valor'" for c in col_names])
        return f"UPDATE {t_name}\nSET {set_clause}\nWHERE <condição>;"

    def generate_delete(self, table_name, schema=None):
        t_name = self.format_table_name(table_name, schema)
        return f"DELETE FROM {t_name}\nWHERE <condição>;"

    def generate_count(self, table_name, schema=None):
        t_name = self.format_table_name(table_name, schema)
        return f"SELECT COUNT(*) FROM {t_name};"

    def generate(self, action, table_name, columns=None, schema=None, limit=100):
        action_upper = str(action or 'SELECT').upper().strip()
        if action_upper == 'SELECT':
            return self.generate_select(table_name, columns=columns, schema=schema, limit=limit)
        elif action_upper == 'INSERT':
            return self.generate_insert(table_name, columns=columns, schema=schema)
        elif action_upper == 'UPDATE':
            return self.generate_update(table_name, columns=columns, schema=schema)
        elif action_upper == 'DELETE':
            return self.generate_delete(table_name, schema=schema)
        elif action_upper in ['COUNT', 'COUNT_ROWS']:
            return self.generate_count(table_name, schema=schema)
        else:
            return self.generate_select(table_name, columns=columns, schema=schema, limit=limit)

class PostgresQueryGenerator(QueryGeneratorStrategy):
    def quote_identifier(self, name):
        safe_name = str(name).replace('"', '""')
        return f'"{safe_name}"'

    def generate_select(self, table_name, columns=None, schema=None, limit=100):
        t_name = self.format_table_name(table_name, schema)
        col_names = self._extract_column_names(columns)
        cols_str = ", ".join([self.quote_identifier(c) for c in col_names]) if col_names else "*"
        return f"SELECT {cols_str}\nFROM {t_name}\nLIMIT {limit};"

class MysqlQueryGenerator(QueryGeneratorStrategy):
    def quote_identifier(self, name):
        safe_name = str(name).replace('`', '``')
        return f'`{safe_name}`'

    def generate_select(self, table_name, columns=None, schema=None, limit=100):
        t_name = self.format_table_name(table_name, schema)
        col_names = self._extract_column_names(columns)
        cols_str = ", ".join([self.quote_identifier(c) for c in col_names]) if col_names else "*"
        return f"SELECT {cols_str}\nFROM {t_name}\nLIMIT {limit};"

class SqlServerQueryGenerator(QueryGeneratorStrategy):
    def quote_identifier(self, name):
        safe_name = str(name).replace(']', ']]')
        return f'[{safe_name}]'

    def generate_select(self, table_name, columns=None, schema=None, limit=100):
        t_name = self.format_table_name(table_name, schema)
        col_names = self._extract_column_names(columns)
        cols_str = ", ".join([self.quote_identifier(c) for c in col_names]) if col_names else "*"
        return f"SELECT TOP {limit} {cols_str}\nFROM {t_name};"

class OracleQueryGenerator(QueryGeneratorStrategy):
    def quote_identifier(self, name):
        safe_name = str(name).replace('"', '""')
        return f'"{safe_name}"'

    def generate_select(self, table_name, columns=None, schema=None, limit=100):
        t_name = self.format_table_name(table_name, schema)
        col_names = self._extract_column_names(columns)
        cols_str = ", ".join([self.quote_identifier(c) for c in col_names]) if col_names else "*"
        return f"SELECT {cols_str}\nFROM {t_name}\nFETCH FIRST {limit} ROWS ONLY;"

class QueryGeneratorFactory:
    @staticmethod
    def get_generator(db_type):
        db_type = str(db_type or 'postgres').lower().strip()
        if db_type in ['sqlserver', 'mssql', 'tsql']:
            return SqlServerQueryGenerator()
        elif db_type in ['mysql', 'mariadb']:
            return MysqlQueryGenerator()
        elif db_type in ['oracle', 'oci']:
            return OracleQueryGenerator()
        return PostgresQueryGenerator()
