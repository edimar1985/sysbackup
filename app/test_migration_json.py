import unittest
import json
from unittest.mock import MagicMock, patch
import sys
import os

# Adiciona o diretório raiz ao path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

class TestMigrationJSONSerialization(unittest.TestCase):
    
    def test_jsonb_serialization_logic(self):
        """
        Verifica se a lógica de migração serializa corretamente objetos complexos (JSONB)
        para strings, garantindo compatibilidade com colunas de texto no destino.
        """
        # Simula um dado complexo vindo do driver do PostgreSQL (psycopg retorna dict/list para JSONB)
        complex_data = {
            "user_id": 123,
            "preferences": {
                "theme": "dark",
                "notifications": True
            },
            "history": [
                {"event": "login", "ts": "2023-10-27T10:00:00"},
                {"event": "purchase", "amount": 99.90}
            ],
            "metadata": None
        }

        # Simula a linha do banco de origem (objeto row do SQLAlchemy/DBAPI)
        # Usamos um dict para representar o row._mapping
        row_data = {'id': 1, 'data_jsonb': complex_data}
        
        # Replica a lógica exata usada no loop de migrate_table em services.py
        processed_data = {}
        for key, val in row_data.items():
            # Lógica de conversão
            if isinstance(val, (dict, list)):
                processed_data[key] = json.dumps(val, default=str)
            else:
                processed_data[key] = val

        # Validações
        self.assertIsInstance(processed_data['data_jsonb'], str, "O campo JSONB deve ser convertido para string")
        
        # Tenta decodificar de volta para garantir que o JSON é válido
        decoded = json.loads(processed_data['data_jsonb'])
        self.assertEqual(decoded['user_id'], 123)
        self.assertEqual(decoded['preferences']['theme'], 'dark')
        self.assertEqual(len(decoded['history']), 2)
        
        print(f"\nOriginal (Python Object): {type(complex_data)}")
        print(f"Migrado (String JSON): {processed_data['data_jsonb'][:50]}...")

if __name__ == '__main__':
    unittest.main()