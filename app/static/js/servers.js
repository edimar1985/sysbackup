document.addEventListener('DOMContentLoaded', function () {
    const serversTableBody = document.getElementById('serversTableBody');
    const testConnectionBtn = document.getElementById('testConnectionBtn');
    const addServerForm = document.getElementById('addServerForm');
    const useAgentCheckbox = document.getElementById('use_agent');
    const agentConfigDiv = document.getElementById('agent_config_div');

    const restartModal = document.getElementById('global-restart-modal');
    const restartServerNameDisplay = document.getElementById('restart-server-name-display');
    const restartPasswordInput = document.getElementById('global-restart-password');
    const confirmRestartBtn = document.getElementById('global-confirm-restart');
    const cancelRestartBtn = document.getElementById('global-cancel-restart');

    const optModal = document.getElementById('optimization-modal');
    const closeOptModalBtn = document.getElementById('close-optimization-modal');
    const optServerName = document.getElementById('opt-server-name');
    const optContentArea = document.getElementById('opt-content-area');
    const optLoading = document.getElementById('opt-loading');
    const optTabBtns = document.querySelectorAll('.opt-tab-btn');

    let currentRestartServerId = null;
    let currentOptServerId = null;
    window.currentOptDestId = null; // Usado globalmente (pelo migration.js)

    // Força a leitura da variável Jinja ignorando modificações de outros scripts
    window.serversData = typeof servers !== 'undefined' ? servers : (window.serversData || {});

    window.renderServersTable = function () {
        try {
            if (!serversTableBody) return;
            serversTableBody.innerHTML = '';

            if (!window.serversData || Object.keys(window.serversData).length === 0) {
                serversTableBody.innerHTML = `<tr><td colspan="5" class="text-center py-4 text-slate-500">Nenhum servidor cadastrado.</td></tr>`;
                return;
            }
            for (const id in window.serversData) {
                const server = window.serversData[id];
                if (!server) continue;

                let envBadge = '';
                if (server.environment === 'Development' || server.environment === 'DEV') {
                    envBadge = '<span class="px-2 py-0.5 rounded text-xs font-medium bg-blue-900/50 text-blue-400 border border-blue-700/50">DEV</span>';
                } else if (server.environment === 'PREPRD') {
                    envBadge = '<span class="px-2 py-0.5 rounded text-xs font-medium bg-amber-900/50 text-amber-400 border border-amber-700/50">PREPRD</span>';
                } else {
                    envBadge = '<span class="px-2 py-0.5 rounded text-xs font-medium bg-red-900/50 text-red-400 border border-red-700/50">PROD</span>';
                }

                let agentBtn = '';
                if (server.use_agent) {
                    agentBtn += `<button data-server-id="${id}" class="text-cyan-400 hover:text-cyan-300 test-agent-btn bg-transparent border-none p-0 cursor-pointer font-medium">Testar</button> <span class="text-gray-600">|</span> `;
                }

                if (server.db_type === 'sqlserver') {
                    agentBtn += `<a href="/server/download_windows_agent_installer/${id}" class="text-indigo-400 hover:text-indigo-300 font-medium" title="Baixar Instalador Portátil (Windows)">Win (Portátil)</a> <span class="text-gray-600">|</span> `;
                } else {
                    agentBtn += `<button data-server-id="${id}" class="text-yellow-400 hover:text-yellow-300 install-agent-btn bg-transparent border-none p-0 cursor-pointer font-medium" title="Instalar via SSH (Linux)">Instalar (SSH)</button> <span class="text-gray-600">|</span> `;
                }

                const row = document.createElement('tr');
                row.className = 'hover:bg-slate-800 transition-colors even:bg-slate-800/50';
                row.dataset.serverId = id;
                row.innerHTML = `
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 font-medium">${server.name || ''}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm">${envBadge}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-400 font-mono">${server.host || ''}:${server.port || ''}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-400">${server.username || server.user || ''}</td>
                <td class="px-6 py-4 whitespace-nowrap text-sm flex space-x-2">
                    ${agentBtn}
                    <button data-server-id="${id}" data-server-name="${server.name}" class="text-amber-400 hover:text-amber-300 restart-server-btn bg-transparent border-none p-0 cursor-pointer font-medium">Reiniciar</button>
                    <span class="text-gray-600">|</span>
                    <button data-server-id="${id}" data-server-name="${server.name}" class="text-purple-400 hover:text-purple-300 optimize-server-btn bg-transparent border-none p-0 cursor-pointer font-medium">Otimizar (IA)</button>
                    <span class="text-gray-600">|</span>
                    <a href="/server/edit/${id}" class="text-blue-400 hover:text-blue-300">Editar</a> |
                    <button data-server-id="${id}" data-server-name="${server.name}" class="text-red-400 hover:text-red-300 delete-server-btn bg-transparent border-none p-0 cursor-pointer font-medium">Excluir</button>
                </td>
            `;
                serversTableBody.appendChild(row);
            }
        } catch (err) {
            console.error("Erro ao renderizar a tabela de servidores:", err);
        }
    };

    if (serversTableBody) {
        serversTableBody.addEventListener('click', async function (e) {
            if (e.target.classList.contains('delete-server-btn')) {
                e.preventDefault();
                const serverId = e.target.dataset.serverId;
                const serverName = e.target.dataset.serverName;

                if (!confirm(`Tem certeza que deseja excluir o servidor "${serverName}"? Esta ação não pode ser desfeita.`)) return;

                try {
                    const response = await fetch(`/server/delete/${encodeURIComponent(serverId)}`, {
                        method: 'POST',
                        headers: {
                            'Content-Type': 'application/json',
                            'X-Requested-With': 'XMLHttpRequest'
                        }
                    });
                    let result = {};
                    try {
                        result = await response.json();
                    } catch (_) {
                        result = { message: `Erro HTTP ${response.status} ao excluir servidor.` };
                    }
                    if (!response.ok) throw new Error(result.message || 'Erro no servidor.');
                    if (window.showToast) window.showToast(result.message, 'success');

                    // Remove do objeto local e re-renderiza
                    delete window.serversData[serverId];
                    window.renderServersTable();
                } catch (error) {
                    if (window.showToast) window.showToast(`Erro ao excluir servidor: ${error.message}`, 'error');
                }
            } else if (e.target.classList.contains('restart-server-btn')) {
                const btn = e.target;
                window.openRestartModal(btn.dataset.serverId, btn.dataset.serverName);
            } else if (e.target.classList.contains('optimize-server-btn')) {
                const btn = e.target;
                window.openOptimizationModal(btn.dataset.serverId, btn.dataset.serverName);
            } else if (e.target.classList.contains('test-agent-btn')) {
                const btn = e.target;
                const serverId = btn.dataset.serverId;
                const originalText = btn.textContent;

                btn.textContent = '...';
                btn.disabled = true;

                try {
                    const response = await fetch(`/test_agent_connection/${encodeURIComponent(serverId)}`, { method: 'POST' });
                    const result = await response.json();

                    if (result.status === 'success') {
                        if (window.showToast) window.showToast(result.message, 'success');
                    } else {
                        if (window.showToast) window.showToast(result.message, 'error');
                    }
                } catch (error) {
                    if (window.showToast) window.showToast(`Erro de conexão: ${error.message}`, 'error');
                } finally {
                    btn.textContent = originalText;
                    btn.disabled = false;
                }
            } else if (e.target.classList.contains('install-agent-btn')) {
                const btn = e.target;
                const serverId = btn.dataset.serverId;

                if (!confirm('Deseja tentar instalar o agente remotamente via SSH? Isso requer que o usuário SSH configurado tenha permissões de sudo.')) return;

                const originalText = btn.textContent;
                btn.textContent = 'Instalando...';
                btn.disabled = true;

                try {
                    const response = await fetch(`/server/install_agent_remote/${encodeURIComponent(serverId)}`, { method: 'POST' });
                    const result = await response.json();
                    if (window.showToast) window.showToast(result.message, result.status === 'success' ? 'success' : 'error');
                } catch (error) {
                    if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error');
                } finally {
                    btn.textContent = originalText;
                    btn.disabled = false;
                }
            }
        });
    }

    if (testConnectionBtn) {
        testConnectionBtn.addEventListener('click', async function () {
            const form = document.getElementById('addServerForm');
            const formData = new FormData(form);

            const originalText = testConnectionBtn.textContent;
            testConnectionBtn.disabled = true;
            testConnectionBtn.textContent = 'Testando...';

            try {
                const response = await fetch('/test_db_connection', {
                    method: 'POST',
                    body: formData
                });
                const result = await response.json();

                if (result.status === 'success') {
                    if (window.showToast) window.showToast(result.message, 'success');
                    else alert('Sucesso: ' + result.message);
                } else {
                    if (window.showToast) window.showToast(result.message, 'error');
                    else alert('Erro: ' + result.message);
                }
            } catch (error) {
                if (window.showToast) window.showToast(`Erro ao testar: ${error.message}`, 'error');
                else alert('Erro ao testar: ' + error.message);
            } finally {
                testConnectionBtn.disabled = false;
                testConnectionBtn.textContent = originalText;
            }
        });
    }

    if (addServerForm) {
        const dbTypeSelect = addServerForm.querySelector('select[name="db_type"]');
        const portInput = addServerForm.querySelector('input[name="port"]');

        if (dbTypeSelect && portInput) {
            dbTypeSelect.addEventListener('change', function () {
                const type = this.value;
                if (type === 'postgres') portInput.value = 5432;
                else if (type === 'sqlserver') portInput.value = 1433;
                else if (type === 'mysql' || type === 'mariadb') portInput.value = 3306;
            });
        }

        addServerForm.addEventListener('submit', async function (e) {
            e.preventDefault();
            console.log("[servers.js] Interceptando envio do formulário de servidor.");

            const addServerBtn = document.getElementById('addServerBtn');
            if (addServerBtn) {
                addServerBtn.disabled = true;
                addServerBtn.textContent = 'Adicionando...';
            }

            const formData = new FormData(addServerForm);

            try {
                console.log("[servers.js] Disparando POST para /add_server...");
                const response = await fetch('/add_server', {
                    method: 'POST',
                    body: formData
                });

                console.log("[servers.js] Resposta recebida do servidor:", response.status);
                const result = await response.json();
                console.log("[servers.js] Payload da resposta:", result);

                if (!response.ok) {
                    throw new Error(result.message || 'Erro desconhecido retornado pelo servidor.');
                }

                if (window.showToast) window.showToast(result.message, 'success');
                else alert("Servidor salvo com sucesso!");

                // Fecha o modal ao salvar
                const modal = document.getElementById('addServerModal');
                if (modal) modal.classList.add('hidden');

                window.serversData = window.serversData || {};
                window.serversData[result.server.id] = result.server;
                window.renderServersTable();

                const allServerSelects = document.querySelectorAll('select[name*="server"]');
                allServerSelects.forEach(select => {
                    const newOption = new Option(result.server.name, result.server.id);
                    select.add(newOption, null);
                });

                addServerForm.reset();

            } catch (error) {
                console.error("[servers.js] Erro capturado no catch:", error);
                if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error');
                else alert(`Erro: ${error.message}`);
            } finally {
                if (addServerBtn) {
                    addServerBtn.disabled = false;
                    addServerBtn.textContent = 'Adicionar Servidor';
                }
            }
        });
    }

    if (useAgentCheckbox && agentConfigDiv) {
        useAgentCheckbox.addEventListener('change', function () {
            if (this.checked) {
                agentConfigDiv.classList.remove('hidden');
            } else {
                agentConfigDiv.classList.add('hidden');
            }
        });
    }

    window.openRestartModal = function (serverId, serverName) {
        currentRestartServerId = serverId;
        if (restartServerNameDisplay) restartServerNameDisplay.textContent = serverName;
        if (restartPasswordInput) restartPasswordInput.value = '';
        if (restartModal) restartModal.classList.remove('hidden');
    };

    if (cancelRestartBtn) {
        cancelRestartBtn.addEventListener('click', () => restartModal.classList.add('hidden'));
    }

    if (confirmRestartBtn) {
        confirmRestartBtn.addEventListener('click', async () => {
            if (!currentRestartServerId) return;
            const password = restartPasswordInput.value;
            if (!password) {
                if (window.showToast) window.showToast('Digite sua senha para confirmar.', 'error');
                return;
            }

            confirmRestartBtn.disabled = true;
            confirmRestartBtn.textContent = 'Reiniciando...';

            try {
                const response = await fetch(`/server/restart_postgres/${encodeURIComponent(currentRestartServerId)}`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ password: password })
                });
                const result = await response.json();

                if (result.status === 'success') {
                    if (window.showToast) window.showToast(result.message, 'success');
                    restartModal.classList.add('hidden');
                } else {
                    if (window.showToast) window.showToast(result.message, 'error');
                }
            } catch (e) {
                if (window.showToast) window.showToast(`Erro de conexão: ${e.message}`, 'error');
            } finally {
                confirmRestartBtn.disabled = false;
                confirmRestartBtn.textContent = 'Reiniciar Serviço';
            }
        });
    }

    window.openOptimizationModal = function (serverId, serverName) {
        currentOptServerId = serverId;
        window.currentOptDestId = null;
        if (optServerName) optServerName.textContent = serverName;
        if (optContentArea) optContentArea.innerHTML = '<div class="text-center text-slate-500 mt-10">Selecione uma opção acima para iniciar a análise.</div>';

        if (optTabBtns) {
            optTabBtns.forEach(btn => {
                btn.classList.remove('bg-blue-600', 'text-white');
                btn.classList.add('text-slate-400');
            });
        }

        if (optModal) optModal.classList.remove('hidden');
    };

    window.openOptimizationModalAction = function (serverId, serverName, action) {
        window.openOptimizationModal(serverId, serverName);
        const targetBtn = document.querySelector(`.opt-tab-btn[data-action="${action}"]`);
        if (targetBtn) targetBtn.click();
    };

    if (closeOptModalBtn) {
        closeOptModalBtn.addEventListener('click', () => optModal.classList.add('hidden'));
    }
    if (optModal) {
        optModal.addEventListener('click', (e) => { if (e.target === optModal) optModal.classList.add('hidden'); });
    }

    if (optTabBtns) {
        optTabBtns.forEach(btn => {
            btn.addEventListener('click', async () => {
                if (!currentOptServerId) return;

                optTabBtns.forEach(b => {
                    b.classList.remove('bg-blue-600', 'text-white');
                    b.classList.add('text-slate-400');
                });
                btn.classList.remove('text-slate-400');
                btn.classList.add('bg-blue-600', 'text-white');

                const action = btn.dataset.action;
                let endpoint = '';
                if (action === 'sizing') {
                    endpoint = window.AI_MIGRATION_SIZING_URL_TEMPLATE
                        ? window.AI_MIGRATION_SIZING_URL_TEMPLATE.replace('SERVER_ID', encodeURIComponent(currentOptServerId))
                        : `/api/suggest_migration_sizing/${encodeURIComponent(currentOptServerId)}`;
                    if (window.currentOptDestId) {
                        endpoint += `?dest_id=${encodeURIComponent(window.currentOptDestId)}`;
                    }
                }
                else if (action === 'tuning') {
                    endpoint = window.AI_POSTGRES_TUNING_URL_TEMPLATE
                        ? window.AI_POSTGRES_TUNING_URL_TEMPLATE.replace('SERVER_ID', encodeURIComponent(currentOptServerId))
                        : `/api/suggest_postgres_tuning/${encodeURIComponent(currentOptServerId)}`;
                }
                else if (action === 'backup') {
                    endpoint = window.AI_BACKUP_WINDOW_URL_TEMPLATE
                        ? window.AI_BACKUP_WINDOW_URL_TEMPLATE.replace('SERVER_ID', encodeURIComponent(currentOptServerId))
                        : `/api/suggest_backup_window/${encodeURIComponent(currentOptServerId)}`;
                }
                else if (action === 'retention') {
                    endpoint = window.AI_GFS_POLICY_URL_TEMPLATE
                        ? window.AI_GFS_POLICY_URL_TEMPLATE.replace('SERVER_ID', encodeURIComponent(currentOptServerId))
                        : `/api/suggest_gfs_policy/${encodeURIComponent(currentOptServerId)}`;
                }

                if (optLoading) optLoading.classList.remove('hidden');

                try {
                    const response = await fetch(endpoint);
                    const data = await response.json();

                    if (data.status === 'success') {
                        if (optContentArea && window.simpleMarkdown) optContentArea.innerHTML = window.simpleMarkdown(data.analysis);
                    } else {
                        if (optContentArea) optContentArea.innerHTML = `<p class="text-red-400">Erro: ${data.message}</p>`;
                    }
                } catch (e) {
                    if (optContentArea) optContentArea.innerHTML = `<p class="text-red-400">Erro de conexão: ${e.message}</p>`;
                } finally {
                    if (optLoading) optLoading.classList.add('hidden');
                }
            });
        });
    }

    window.renderServersTable();
});