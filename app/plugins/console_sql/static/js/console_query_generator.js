/**
 * Módulo Gerador de Consultas SQL Inteligente
 * Integração com a API Python (Strategy Pattern) para gerar comandos DML.
 */

const SqlQueryGenerator = {
    // 1. Função isolada para chamar a API Flask
    async generateFromBackend(serverId, dbName, schemaName, tableName, action) {
        try {
            const response = await fetch('/console_sql/generate_query', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    // Adicione token CSRF aqui se estiver usando Flask-WTF CSRFProtect
                },
                body: JSON.stringify({
                    server_id: serverId,
                    db_name: dbName,
                    schema_name: schemaName,
                    table_name: tableName,
                    action: action
                })
            });

            const data = await response.json();

            if (!response.ok || data.status === 'error') {
                throw new Error(data.message || 'Erro desconhecido ao gerar a query.');
            }

            return data.query;
        } catch (error) {
            console.error('Erro na geração da query:', error);
            alert('Falha ao gerar query: ' + error.message);
            return null;
        }
    },

    // 2. Inserção Inteligente: Cola o texto onde o cursor do usuário está
    insertIntoEditor(text) {
        // Detecta CodeMirror (usado em muitos painéis SQL modernos)
        const cmElement = document.querySelector('.CodeMirror');
        if (cmElement && cmElement.CodeMirror) {
            const doc = cmElement.CodeMirror.getDoc();
            const cursor = doc.getCursor();
            doc.replaceRange(text + '\n', cursor);
            cmElement.CodeMirror.focus();
            return;
        }

        // Detecta Ace Editor
        if (typeof ace !== 'undefined') {
            const editorElement = document.querySelector('.ace_editor');
            if (editorElement) {
                const editor = ace.edit(editorElement.id);
                editor.session.insert(editor.getCursorPosition(), text + '\n');
                editor.focus();
                return;
            }
        }

        // Fallback: Textarea padrão (Substitua '#sql-editor' pelo ID real do seu textarea)
        const textarea = document.getElementById('sql-editor') || document.querySelector('textarea[name="query"]');
        if (textarea) {
            const startPos = textarea.selectionStart;
            const endPos = textarea.selectionEnd;
            const textBefore = textarea.value.substring(0, startPos);
            const textAfter = textarea.value.substring(endPos, textarea.value.length);

            textarea.value = textBefore + text + '\n' + textAfter;

            // Reposiciona o cursor após o texto colado
            const newPos = startPos + text.length + 1;
            textarea.selectionStart = newPos;
            textarea.selectionEnd = newPos;
            textarea.focus();
        } else {
            console.warn('Editor SQL não encontrado para inserir o texto. Query gerada:\n', text);
        }
    },

    // 3. Inicializador com Event Delegation
    init() {
        document.addEventListener('click', async (event) => {
            // Escuta cliques em qualquer elemento que tenha a classe 'generate-query-btn'
            const btn = event.target.closest('.generate-query-btn');
            if (!btn) return;

            event.preventDefault();

            // Extrai parâmetros do HTML (data-action="SELECT", etc.)
            const action = btn.dataset.action;
            const serverId = document.getElementById('current_server_id')?.value || btn.dataset.server;
            const dbName = document.getElementById('current_db_name')?.value || btn.dataset.db;
            const schemaName = btn.dataset.schema || '';
            const tableName = btn.dataset.table;

            if (!serverId || !dbName || !tableName) {
                alert('Dados insuficientes. Selecione a conexão e a tabela.');
                return;
            }

            // Feedback de Carregamento Inteligente no próprio botão clicado
            const originalHtml = btn.innerHTML;
            btn.innerHTML = '<span class="spinner-border spinner-border-sm" style="margin-right: 5px;"></span>...';
            btn.style.pointerEvents = 'none';

            const query = await this.generateFromBackend(serverId, dbName, schemaName, tableName, action);

            if (query) this.insertIntoEditor(query);

            // Restaura o botão
            btn.innerHTML = originalHtml;
            btn.style.pointerEvents = 'auto';
        });
    }
};

// Inicia o módulo quando o HTML estiver totalmente carregado
document.addEventListener('DOMContentLoaded', () => {
    SqlQueryGenerator.init();

    // Constrói e injeta o Modal de Exportação do Console dinamicamente
    if (!document.getElementById('console-export-modal')) {
        const modalHtml = `
        <div id="console-export-modal" class="hidden fixed inset-0 bg-gray-900 bg-opacity-75 z-[100] flex items-center justify-center p-4">
            <div class="bg-slate-800/95 rounded-xl shadow-2xl border border-blue-500 max-w-md w-full p-6 relative">
                <button id="close-console-export" class="absolute top-4 right-4 text-slate-400 hover:text-white">&times;</button>
                <h2 class="text-xl font-bold text-blue-400 mb-4 flex items-center gap-2">
                    <svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4"></path></svg>
                    Exportar Tabela
                </h2>
                <p class="text-sm text-slate-300 mb-4">Tabela selecionada: <span id="console-export-table-name" class="font-mono text-cyan-400 font-bold"></span></p>
                
                <form id="consoleExportForm" class="space-y-4">
                    <input type="hidden" id="console-export-server">
                    <input type="hidden" id="console-export-db">
                    <input type="hidden" id="console-export-schema">
                    <input type="hidden" id="console-export-table">
                    
                    <div>
                        <label class="block text-sm font-medium text-slate-300 mb-1">Formato de Exportação</label>
                        <select id="console-export-format" required class="w-full bg-slate-900 border border-slate-600 rounded px-3 py-2 text-white focus:ring-blue-500">
                            <option value="csv">CSV (Valores separados por vírgula)</option>
                            <option value="txt">TEXT (Texto Tabular)</option>
                            <option value="sql_data">SQL (Apenas Dados - INSERTs)</option>
                            <option value="sql_schema">SQL (Apenas Estrutura - CREATE)</option>
                            <option value="sql_all">SQL (Estrutura e Dados)</option>
                        </select>
                    </div>
                    
                    <button type="submit" id="btn-confirm-console-export" class="w-full py-2.5 bg-blue-600 hover:bg-blue-500 text-white rounded-lg font-bold shadow-lg transition-colors">Iniciar Exportação</button>
                </form>
            </div>
        </div>`;
        document.body.insertAdjacentHTML('beforeend', modalHtml);

        document.getElementById('consoleExportForm').addEventListener('submit', async (e) => {
            e.preventDefault();
            const btn = document.getElementById('btn-confirm-console-export');
            btn.disabled = true;
            btn.innerHTML = '<svg class="animate-spin h-4 w-4 mr-2 inline" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg> Exportando...';

            const payload = {
                server_id: document.getElementById('console-export-server').value,
                db_name: document.getElementById('console-export-db').value,
                schema_name: document.getElementById('console-export-schema').value,
                table_name: document.getElementById('console-export-table').value,
                export_format: document.getElementById('console-export-format').value
            };

            try {
                // Envia para a rota de exportação nativa (independente de plugins)
                const response = await fetch('/api/export_table', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(payload)
                });

                const contentType = response.headers.get("content-type");
                if (!contentType || !contentType.includes("application/json")) {
                    if (response.status === 404) {
                        throw new Error("Rota não encontrada. Certifique-se de ter reiniciado o servidor Web após salvar as alterações no Python.");
                    }
                    throw new Error(`O servidor retornou um erro inesperado (HTTP ${response.status}).`);
                }

                const result = await response.json();
                if (!response.ok) throw new Error(result.message || 'Erro no servidor.');

                if (window.showToast) window.showToast('Tarefa de exportação iniciada!', 'success');

                if (result.export_details) {
                    if (!window.tableExportsData) window.tableExportsData = [];
                    window.tableExportsData.unshift(result.export_details);
                    if (window.renderExportsTable) window.renderExportsTable();
                }
                if (window.monitorBackupProgress && result.export_details) {
                    window.monitorBackupProgress(result.export_details.task_id);
                }

                document.getElementById('console-export-modal').classList.add('hidden');

                // Abre o modal de Downloads para acompanhar o progresso em tempo real
                const histModal = document.getElementById('console-exports-history-modal');
                if (histModal) {
                    histModal.classList.remove('hidden');
                    if (window.loadAndRenderConsoleExportsHistory) {
                        window.loadAndRenderConsoleExportsHistory();
                    }
                }

            } catch (error) {
                if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error');
                else alert(`Erro: ${error.message}`);
            } finally {
                btn.disabled = false;
                btn.textContent = 'Iniciar Exportação';
            }
        });

        document.getElementById('close-console-export').addEventListener('click', () => {
            document.getElementById('console-export-modal').classList.add('hidden');
        });

        // =====================================================================
        // CONSTRUTOR DO MODAL DE HISTÓRICO DE DOWNLOADS (NATIVO NO CONSOLE)
        // =====================================================================
        if (!document.getElementById('console-exports-history-modal')) {
            const historyModalHtml = `
            <div id="console-exports-history-modal" class="hidden fixed inset-0 bg-gray-900 bg-opacity-75 z-[100] flex items-center justify-center p-4">
                <div class="bg-slate-800/95 rounded-xl shadow-2xl border border-cyan-500 max-w-5xl w-full p-6 relative max-h-[90vh] flex flex-col">
                    <button id="close-exports-history" class="absolute top-4 right-4 text-slate-400 hover:text-white">&times;</button>
                    <h2 class="text-xl font-bold text-cyan-400 mb-4 flex items-center gap-2">
                        <svg class="w-6 h-6" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4"></path></svg>
                        Downloads (Exportações de Dados)
                    </h2>
                    <div class="overflow-y-auto flex-grow rounded-lg border border-slate-700/50">
                        <table class="min-w-full divide-y divide-slate-700/50">
                            <thead class="bg-slate-900/80 sticky top-0">
                                <tr>
                                    <th class="px-4 py-3 text-left text-xs font-bold text-slate-400 uppercase">Data</th>
                                    <th class="px-4 py-3 text-left text-xs font-bold text-slate-400 uppercase">Banco</th>
                                    <th class="px-4 py-3 text-left text-xs font-bold text-slate-400 uppercase">Tabela</th>
                                    <th class="px-4 py-3 text-left text-xs font-bold text-slate-400 uppercase">Formato</th>
                                    <th class="px-4 py-3 text-left text-xs font-bold text-slate-400 uppercase">Status</th>
                                    <th class="px-4 py-3 text-left text-xs font-bold text-slate-400 uppercase">Ação</th>
                                </tr>
                            </thead>
                            <tbody id="console-exports-history-body" class="bg-slate-800/50 divide-y divide-slate-700/50">
                            </tbody>
                        </table>
                    </div>
                    <div class="mt-4 flex justify-between items-center">
                        <span class="text-xs text-slate-400">Dica: Se um status estiver em processamento, clique em Atualizar Lista.</span>
                        <button id="refresh-exports-btn" class="px-4 py-2 bg-slate-700 hover:bg-slate-600 border border-slate-600 text-white font-semibold rounded-lg text-sm transition-colors shadow">Atualizar Lista</button>
                    </div>
                </div>
            </div>`;
            document.body.insertAdjacentHTML('beforeend', historyModalHtml);

            let exportsPollingTimer = null;

            window.renderConsoleExportsHistory = function () {
                const tbody = document.getElementById('console-exports-history-body');
                if (!tbody) return;
                tbody.innerHTML = '';

                const exportsList = window.tableExportsData || [];
                if (exportsList.length === 0) {
                    tbody.innerHTML = '<tr><td colspan="6" class="px-4 py-8 text-center text-slate-500 text-sm italic">Nenhuma exportação encontrada.</td></tr>';
                    return;
                }

                let hasProcessing = false;

                exportsList.forEach(exp => {
                    const tr = document.createElement('tr');
                    tr.className = 'hover:bg-slate-800/80 transition-colors';

                    let statusBadge = `<span class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-blue-900/50 text-blue-400 border border-blue-700/50">${exp.status}</span>`;
                    let actionBtn = `<span class="text-slate-500 text-xs">-</span>`;

                    if (exp.status === 'Success') {
                        statusBadge = `<span class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-emerald-900/50 text-cyan-400 border border-emerald-700/50">Concluído</span>`;
                        actionBtn = `<a href="/api/download_export/${exp.id}" class="inline-flex items-center px-3 py-1 bg-purple-600 hover:bg-purple-500 text-white rounded text-xs font-bold transition-colors shadow" download>Download</a>`;
                    } else if (exp.status === 'Failed') {
                        const errSafe = (exp.error_details || 'Erro desconhecido').replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/"/g, '&quot;');
                        statusBadge = `<span class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-red-900/50 text-red-400 border border-red-700/50">Falha</span>`;
                        actionBtn = `<button type="button" class="text-red-400 hover:text-red-300 text-xs font-semibold underline cursor-pointer" onclick="alert('Detalhes da Falha:\\n\\n' + '${errSafe}')">Ver Erro</button>`;
                    } else if (exp.status === 'Running' || exp.status === 'Pending') {
                        hasProcessing = true;
                        statusBadge = `<span class="inline-flex items-center px-2 py-0.5 rounded text-xs font-medium bg-yellow-900/50 text-yellow-400 border border-yellow-700/50 animate-pulse">Processando</span>`;
                        actionBtn = `<span class="text-yellow-400/70 text-xs italic">Aguarde...</span>`;
                    }

                    tr.innerHTML = `
                        <td class="px-4 py-3 whitespace-nowrap text-sm text-slate-300">${exp.created_at || '-'}</td>
                        <td class="px-4 py-3 whitespace-nowrap text-sm text-slate-300"><span class="truncate max-w-[120px] inline-block" title="${exp.database_name}">${exp.database_name}</span></td>
                        <td class="px-4 py-3 whitespace-nowrap text-sm text-cyan-400 font-mono">${exp.schema_name ? exp.schema_name + '.' : ''}${exp.table_name}</td>
                        <td class="px-4 py-3 whitespace-nowrap text-sm text-slate-400 font-bold">${(exp.export_format || '').toUpperCase()}</td>
                        <td class="px-4 py-3 whitespace-nowrap text-sm">${statusBadge}</td>
                        <td class="px-4 py-3 whitespace-nowrap text-sm">${actionBtn}</td>
                    `;
                    tbody.appendChild(tr);
                });

                // Polling automático enquanto houver itens em processamento e o modal estiver aberto
                if (exportsPollingTimer) clearTimeout(exportsPollingTimer);
                const modal = document.getElementById('console-exports-history-modal');
                if (hasProcessing && modal && !modal.classList.contains('hidden')) {
                    exportsPollingTimer = setTimeout(() => {
                        window.loadAndRenderConsoleExportsHistory();
                    }, 3000);
                }
            };

            window.loadAndRenderConsoleExportsHistory = async function () {
                const tbody = document.getElementById('console-exports-history-body');
                if (tbody && (!window.tableExportsData || window.tableExportsData.length === 0)) {
                    tbody.innerHTML = '<tr><td colspan="6" class="px-4 py-8 text-center text-cyan-400 text-sm animate-pulse">Carregando histórico...</td></tr>';
                }

                try {
                    const res = await fetch('/api/table_exports');
                    if (res.ok) {
                        const data = await res.json();
                        if (Array.isArray(data)) {
                            window.tableExportsData = data;
                            if (window.renderExportsTable) window.renderExportsTable();
                        }
                    } else {
                        const err = await res.json().catch(() => ({}));
                        if (tbody && (!window.tableExportsData || window.tableExportsData.length === 0)) {
                            tbody.innerHTML = `<tr><td colspan="6" class="px-4 py-8 text-center text-red-400 text-sm italic">Erro ao carregar histórico: ${err.error || 'HTTP ' + res.status}</td></tr>`;
                            return;
                        }
                    }
                } catch (err) {
                    console.warn("Aviso ao carregar /api/table_exports:", err);
                    if (tbody && (!window.tableExportsData || window.tableExportsData.length === 0)) {
                        tbody.innerHTML = `<tr><td colspan="6" class="px-4 py-8 text-center text-red-400 text-sm italic">Falha de rede ao consultar exportações.</td></tr>`;
                        return;
                    }
                }

                window.renderConsoleExportsHistory();
            };

            document.getElementById('close-exports-history').addEventListener('click', () => {
                if (exportsPollingTimer) clearTimeout(exportsPollingTimer);
                document.getElementById('console-exports-history-modal').classList.add('hidden');
            });

            document.getElementById('refresh-exports-btn').addEventListener('click', async () => {
                const btn = document.getElementById('refresh-exports-btn');
                btn.disabled = true;
                const oldHtml = btn.innerHTML;
                btn.innerHTML = '<span class="inline-block animate-spin mr-1">↻</span> Atualizando...';
                await window.loadAndRenderConsoleExportsHistory();
                btn.disabled = false;
                btn.innerHTML = oldHtml;
            });

            document.addEventListener('click', (e) => {
                const historyBtn = e.target.closest('#btn-show-exports-history');
                if (historyBtn) {
                    e.preventDefault();
                    const modal = document.getElementById('console-exports-history-modal');
                    if (modal) modal.classList.remove('hidden');
                    window.loadAndRenderConsoleExportsHistory();
                }
            });
        }
    }
});
