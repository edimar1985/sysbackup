/* =============================================================
   app.js — PostgreSQL Control Panel
   Extraído do index.html para permitir cache pelo browser.
   v1.0.0
   ============================================================= */

// ---------------------------------------------------------------------------
// Constantes e configurações
// ---------------------------------------------------------------------------
const MAX_LOG_ENTRIES = 200;   // Limite máximo de linhas no console/log
const DEBOUNCE_DELAY = 300;   // ms aguardados antes de disparar chamada à API

// Cache local de databases por servidor — evita re-chamadas à API para o mesmo
// servidor dentro da mesma sessão (Map: serverId → string[])
const dbCache = new Map();

// AbortController por select — cancela fetch anterior ao trocar de servidor
let abortOrigem = null;
let abortDestino = null;

// API Key para Gemini (vazio — preenchido pelo Canvas/env)
const apiKey = "";
const model = "gemini-2.5-flash-preview-09-2025";

// Variáveis globais (injetadas pelo Flask via template)
// `servers` é definido em linha no template antes deste script ser carregado.

// ---------------------------------------------------------------------------
// Elementos de autenticação
// ---------------------------------------------------------------------------
const loginView = document.getElementById('loginView');
const mainApp = document.getElementById('mainApp');
const loginForm = document.getElementById('loginForm');
const loginError = document.getElementById('loginError');
const logoutButton = document.getElementById('logoutButton');

// ---------------------------------------------------------------------------
// Elementos de Navegação
// ---------------------------------------------------------------------------
const tabButtons = document.querySelectorAll('.tab-button');
const tabContents = document.querySelectorAll('[data-tab-content]');

// ---------------------------------------------------------------------------
// Elementos da Aba Restore
// ---------------------------------------------------------------------------
const form = document.getElementById('restoreForm');
const startButton = document.getElementById('startButton');
const analyzeButton = document.getElementById('analyzeButton');
const riskAnalysisOutput = document.getElementById('riskAnalysisOutput');
const riskAnalysisContainer = document.getElementById('riskAnalysisContainer');
const riskAnalysisLoader = document.getElementById('riskAnalysisLoader');
const serverOrigemSelect = document.getElementById('server_origem');
const dbOrigemSelect = document.getElementById('db_origem');
const serverDestinoSelect = document.getElementById('server_destino');
const dbDestinoSelect = document.getElementById('db_destino');

// ---------------------------------------------------------------------------
// Elementos de Progresso
// ---------------------------------------------------------------------------
const progressBar = document.getElementById('progressBar');
const progressBarText = document.getElementById('progressBarText');
const logOutput = document.getElementById('log-output');

let eventSource = null;
let activeTab = localStorage.getItem('activeTab') || 'dashboard';

// ---------------------------------------------------------------------------
// Utilitários
// ---------------------------------------------------------------------------

/**
 * Debounce — evita múltiplas chamadas rápidas para a mesma função.
 * @param {Function} fn  Função a ser executada após o delay.
 * @param {number}   ms  Tempo de espera em milissegundos.
 */
function debounce(fn, ms) {
    let timer;
    return function (...args) {
        clearTimeout(timer);
        timer = setTimeout(() => fn.apply(this, args), ms);
    };
}

// ---------------------------------------------------------------------------
// Autenticação e Navegação
// ---------------------------------------------------------------------------

function checkAuthentication() {
    const isAuthenticated = localStorage.getItem('auth_token') === 'mock_token';
    if (loginView && mainApp) {
        if (isAuthenticated) {
            loginView.classList.add('hidden');
            mainApp.classList.remove('hidden');
        } else {
            loginView.classList.remove('hidden');
            mainApp.classList.add('hidden');
        }
    }
    showTab(activeTab);
}

if (loginForm) {
    loginForm.addEventListener('submit', (e) => {
        e.preventDefault();
        const user = document.getElementById('username').value;
        const pass = document.getElementById('password').value;

        if (user === 'admin' && pass === 'admin') {
            localStorage.setItem('auth_token', 'mock_token');
            if (loginError) loginError.classList.add('hidden');
            checkAuthentication();
        } else {
            if (loginError) loginError.classList.remove('hidden');
        }
    });
}

if (logoutButton) {
    logoutButton.addEventListener('click', () => {
        localStorage.removeItem('auth_token');
        checkAuthentication();
    });
}

function showTab(tabId) {
    tabContents.forEach(content => content.classList.add('hidden'));
    tabButtons.forEach(button => {
        button.classList.remove('tab-active', 'active');
        button.classList.add('text-gray-400');
    });

    // Remove prefixos caso seja passado como '#tabName' ou 'tabNameTab'
    const cleanTabId = tabId.replace('#', '').replace('Tab', '');

    const tabEl = document.getElementById(cleanTabId + 'Tab');
    if (tabEl) tabEl.classList.remove('hidden');

    const activeBtn = document.querySelector(`[data-tab="${cleanTabId}"]`);
    if (activeBtn) {
        activeBtn.classList.add('tab-active', 'active');
        activeBtn.classList.remove('text-gray-400');
    }

    activeTab = cleanTabId;
    localStorage.setItem('activeTab', cleanTabId);

    if (cleanTabId === 'restore') {
        checkFormCompletion();
    }

    if (cleanTabId === 'sqlConsole' && window.sqlEditor) {
        setTimeout(() => window.sqlEditor.refresh(), 50);
    }

    if (typeof window.initAllDockablePanels === 'function') {
        setTimeout(window.initAllDockablePanels, 10);
    }

    // HOOK: Avisa os plugins que a aba mudou
    document.dispatchEvent(new CustomEvent('app:tabChanged', { detail: { tabId: cleanTabId } }));
}
window.showTab = showTab;

tabButtons.forEach(button => {
    button.addEventListener('click', (e) => {
        showTab(e.target.dataset.tab);
    });
});

// ---------------------------------------------------------------------------
// Log / Console
// ---------------------------------------------------------------------------

/**
 * Adiciona uma entrada ao console de log.
 * Usa DocumentFragment para uma única inserção no DOM (sem reflow intermediário).
 * Limita o DOM a MAX_LOG_ENTRIES linhas para evitar consumo excessivo de memória.
 */
function addLogMessage(message, isError = false) {
    const now = new Date().toLocaleTimeString();

    if (isError) {
        console.error(`[${now}] ${message}`);
        if (window.showToast) {
            window.showToast(message, 'error');
        }
    } else {
        console.log(`[${now}] ${message}`);
    }

    if (logOutput) {
        const fragment = document.createDocumentFragment();
        const logEntry = document.createElement('div');
        logEntry.textContent = `[${now}] ${message}`;
        logEntry.className = isError ? 'text-red-400' : 'text-gray-200';
        fragment.appendChild(logEntry);
        logOutput.appendChild(fragment);

        // Remover entradas antigas para limitar o tamanho do DOM
        while (logOutput.children.length > MAX_LOG_ENTRIES) {
            logOutput.removeChild(logOutput.firstChild);
        }

        logOutput.scrollTop = logOutput.scrollHeight;
    }

    // HOOK: Avisa os plugins que um novo log foi gerado
    document.dispatchEvent(new CustomEvent('app:logUpdated', { detail: { message, isError } }));
}

// ---------------------------------------------------------------------------
// Formulário — Aba Restore
// ---------------------------------------------------------------------------

async function loadDatabases(serverId, dbSelectElement, abortHolder) {
    dbSelectElement.innerHTML = '<option value="" disabled selected>Carregando bases...</option>';
    dbSelectElement.disabled = true;
    dbSelectElement.classList.replace('text-gray-200', 'text-gray-400');

    if (!serverId) {
        dbSelectElement.innerHTML = '<option value="" disabled selected>Aguardando seleção do servidor...</option>';
        return;
    }

    // Verifica se temos o resultado em cache para este servidor
    if (dbCache.has(serverId)) {
        const cachedDbs = dbCache.get(serverId);
        _populateDbSelect(dbSelectElement, cachedDbs);
        return;
    }

    // Cancela request anterior para este select (caso trocou de servidor rápido)
    if (abortHolder.controller) {
        abortHolder.controller.abort();
    }
    abortHolder.controller = new AbortController();

    try {
        const response = await fetch(`/api/databases/${encodeURIComponent(serverId)}`, {
            signal: abortHolder.controller.signal
        });
        const dbs = await response.json();

        if (dbs.error) {
            addLogMessage(`Erro ao carregar DBs para ${serverId}: ${dbs.error}`, true);
            dbSelectElement.innerHTML = `<option value="" disabled selected title="${dbs.error}">Erro: ${dbs.error.substring(0, 50)}...</option>`;
            dbSelectElement.classList.replace('text-gray-200', 'text-gray-400');
            return;
        }

        // Armazena no cache local para evitar re-chamadas
        dbCache.set(serverId, dbs);
        _populateDbSelect(dbSelectElement, dbs);
    } catch (error) {
        if (error.name === 'AbortError') return; // Request cancelado intencionalmente
        addLogMessage(`Erro de comunicação: ${error.message}`, true);
        dbSelectElement.innerHTML = `<option value="" disabled selected>Erro: ${error.message}</option>`;
        dbSelectElement.classList.replace('text-gray-200', 'text-gray-400');
    }
}

/** Preenche o select de databases com uma lista de nomes. */
function _populateDbSelect(selectEl, dbs) {
    const fragment = document.createDocumentFragment();
    const placeholder = document.createElement('option');
    placeholder.value = '';
    placeholder.disabled = true;
    placeholder.selected = true;
    placeholder.textContent = 'Selecione a Base';
    fragment.appendChild(placeholder);

    dbs.forEach(db => {
        const option = document.createElement('option');
        option.value = db;
        option.textContent = db;
        fragment.appendChild(option);
    });

    selectEl.innerHTML = ''; // limpa de uma vez
    selectEl.appendChild(fragment); // uma única inserção no DOM
    selectEl.disabled = false;
    selectEl.classList.replace('text-gray-400', 'text-gray-200');
}

function checkFormCompletion() {
    if (!serverOrigemSelect || !dbOrigemSelect || !serverDestinoSelect || !dbDestinoSelect || !startButton || !analyzeButton) return;

    const isComplete = (
        serverOrigemSelect.value &&
        dbOrigemSelect.value &&
        serverDestinoSelect.value &&
        dbDestinoSelect.value
    );

    startButton.disabled = !isComplete;
    analyzeButton.disabled = !isComplete;

    if (!isComplete) {
        riskAnalysisOutput.innerHTML = 'Selecione os ambientes de Origem e Destino e clique em "Analisar Risco de Restore".';
        riskAnalysisContainer.classList.add('hidden');
    }
}

// Listeners com debounce para evitar múltiplas chamadas rápidas à API
// AbortHolder permite cancelar o fetch anterior ao trocar de servidor rápido
const originAbort = { controller: null };
const destAbort = { controller: null };

const debouncedLoadOrigem = debounce((value) => loadDatabases(value, dbOrigemSelect, originAbort), DEBOUNCE_DELAY);
const debouncedLoadDestino = debounce((value) => loadDatabases(value, dbDestinoSelect, destAbort), DEBOUNCE_DELAY);

if (serverOrigemSelect) {
    serverOrigemSelect.addEventListener('change', (e) => {
        debouncedLoadOrigem(e.target.value);
        checkFormCompletion();
    });
}

if (serverDestinoSelect) {
    serverDestinoSelect.addEventListener('change', (e) => {
        debouncedLoadDestino(e.target.value);
        checkFormCompletion();
    });
}

[dbOrigemSelect, dbDestinoSelect].forEach(select => {
    if (select) {
        select.addEventListener('change', checkFormCompletion);
    }
});

// ---------------------------------------------------------------------------
// Análise de Risco — Gemini AI
// ---------------------------------------------------------------------------

async function analyzeRestoreRisk() {
    const srcId = serverOrigemSelect.value;
    const dstId = serverDestinoSelect.value;
    const srcDb = dbOrigemSelect.value;
    const dstDb = dbDestinoSelect.value;

    if (!srcId || !dstId || !srcDb || !dstDb) return;

    const sourceInfo = servers[srcId];
    const targetInfo = servers[dstId];

    riskAnalysisContainer.classList.remove('hidden');
    riskAnalysisOutput.innerHTML = '';
    riskAnalysisLoader.classList.remove('hidden');
    analyzeButton.disabled = true;

    const systemPrompt = "Você é um Analista de Risco Sênior de DevOps e DBA. Sua tarefa é analisar uma operação de 'restore' de banco de dados PostgreSQL entre dois ambientes. Gere uma análise de risco concisa (máximo 4 pontos) sobre o impacto potencial da operação, considerando os nomes dos servidores e bases (produção, homologação, desenvolvimento). Use a língua portuguesa. Apresente o resultado em uma lista Markdown com cabeçalhos fortes.";

    const userQuery = `Analise o risco e impacto da seguinte operação de restore:\n
        ORIGEM: Servidor "${sourceInfo.name}" (Host: ${sourceInfo.host}), Base: "${srcDb}".
        DESTINO: Servidor "${targetInfo.name}" (Host: ${targetInfo.host}), Base: "${dstDb}".
        Foco: Impacto na continuidade do serviço, segurança de dados e ambiente.`;

    const apiUrl = `https://generativelanguage.googleapis.com/v1beta/models/${model}:generateContent?key=${apiKey}`;
    const payload = {
        contents: [{ parts: [{ text: userQuery }] }],
        systemInstruction: { parts: [{ text: systemPrompt }] },
    };

    let response;
    let attempts = 0;
    const maxAttempts = 3;

    while (attempts < maxAttempts) {
        try {
            response = await fetch(apiUrl, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(payload)
            });

            if (response.ok) break;

            const backoff = (2 ** attempts) * 1000;
            console.warn(`Attempt ${attempts + 1} failed. Retrying in ${backoff / 1000}s...`);
            await new Promise(resolve => setTimeout(resolve, backoff));
            attempts++;
        } catch (error) {
            console.error("Fetch error:", error);
            riskAnalysisOutput.innerHTML = `<p class="text-red-400">❌ Erro de rede ou comunicação com a API Gemini.</p>`;
            riskAnalysisLoader.classList.add('hidden');
            analyzeButton.disabled = false;
            return;
        }
    }

    riskAnalysisLoader.classList.add('hidden');
    analyzeButton.disabled = false;

    if (!response || !response.ok) {
        riskAnalysisOutput.innerHTML = `<p class="text-red-400">❌ Falha na análise após ${maxAttempts} tentativas. Status: ${response?.status || 'N/A'}</p>`;
        return;
    }

    const result = await response.json();
    const text = result.candidates?.[0]?.content?.parts?.[0]?.text;

    if (text) {
        let htmlText = text.replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>');
        htmlText = htmlText.replace(/^- (.*)/gm, '<li>$1</li>');
        htmlText = htmlText.replace(/(<li>.*<\/li>)/s, '<ul>$1</ul>');
        riskAnalysisOutput.innerHTML = htmlText || '<p>Análise gerada, mas está vazia.</p>';
    } else {
        riskAnalysisOutput.innerHTML = `<p class="text-red-400">❌ A API não retornou uma análise válida.</p>`;
    }
}

if (analyzeButton) {
    analyzeButton.addEventListener('click', analyzeRestoreRisk);
}

// ---------------------------------------------------------------------------
// Iniciar Backup e Restore — SSE
// ---------------------------------------------------------------------------

if (form) {
    form.addEventListener('submit', async (e) => {
        e.preventDefault();

        const formData = {
            server_origem: serverOrigemSelect ? serverOrigemSelect.value : '',
            db_origem: dbOrigemSelect ? dbOrigemSelect.value : '',
            server_destino: serverDestinoSelect ? serverDestinoSelect.value : '',
            db_destino: dbDestinoSelect ? dbDestinoSelect.value : ''
        };

        if (logOutput) logOutput.innerHTML = '';
        addLogMessage('Iniciando requisição ao servidor Flask...');
        startButton.disabled = true;
        analyzeButton.disabled = true;
        startButton.textContent = 'Processando... Aguarde.';

        try {
            const response = await fetch('/restores/start_restore', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(formData)
            });

            const result = await response.json();

            if (response.ok && result.status === 'success') {
                addLogMessage(result.message);
                startProgressStream(result.restore_details.task_id);
            } else {
                addLogMessage(`Falha ao iniciar processo: ${result.message}`, true);
                startButton.disabled = false;
                analyzeButton.disabled = false;
                startButton.textContent = 'Iniciar Backup e Restore';
            }
        } catch (error) {
            addLogMessage(`Erro de rede ao iniciar: ${error.message}`, true);
            startButton.disabled = false;
            analyzeButton.disabled = false;
            startButton.textContent = 'Iniciar Backup e Restore';
        }
    });
}

function startProgressStream(taskId) {
    if (eventSource) {
        eventSource.close();
    }

    if (!taskId) {
        console.error("TaskId não fornecido para startProgressStream");
        return;
    }

    eventSource = new EventSource(`/progress/${taskId}`);

    eventSource.onmessage = (event) => {
        const { percentage: percent, message, running } = JSON.parse(event.data);

        if (percent === -1) {
            progressBar.style.width = '100%';
            progressBar.className = 'bg-red-600 h-2.5 rounded-full';
            progressBarText.textContent = 'ERRO CRÍTICO!';
            addLogMessage(message, true);
            eventSource.close();
            checkFormCompletion();
            startButton.textContent = 'Iniciar Backup e Restore';
        } else {
            progressBar.style.width = `${percent}%`;
            progressBarText.textContent = `${percent}% Concluído`;
            addLogMessage(message);
        }

        if (percent === 100 && !running) {
            addLogMessage('🎉 Processo finalizado. Conexão de progresso encerrada.');
            eventSource.close();
            checkFormCompletion();
            startButton.textContent = 'Iniciar Novo Restore';
        }
    };

    eventSource.onerror = (err) => {
        if (err.eventPhase === EventSource.CLOSED) return;
        addLogMessage('Erro na conexão de progresso (SSE). Tentando reconectar...', true);
    };
}

/**
 * Solicita análise de log via IA e exibe no modal.
 */
async function analyzeTaskLog(taskType, taskId) {
    // Busca resiliente (tenta camelCase e kebab-case)
    const modal = document.getElementById('aiAnalysisModal') || document.getElementById('ai-analysis-modal');
    const content = document.getElementById('aiAnalysisContent') || document.getElementById('ai-analysis-content');

    if (!modal || !content) {
        console.error('Elementos do modal de análise IA não encontrados no DOM.');
        return;
    }

    content.innerHTML = '<div class="flex items-center justify-center p-8"><div class="animate-spin rounded-full h-8 w-8 border-b-2 border-blue-500"></div><span class="ml-3 text-gray-400">IA analisando logs...</span></div>';
    // Remove a classe hidden (Tailwind) ou define display block
    modal.classList.remove('hidden');
    modal.style.display = 'block';

    try {
        let url = `/analyze_log/${taskType}/${taskId}`;
        if (window.AI_ANALYZE_URL_TEMPLATE) {
            url = window.AI_ANALYZE_URL_TEMPLATE
                .replace('TASK_TYPE', taskType)
                .replace('TASK_ID', taskId);
        }
        const response = await fetch(url, { method: 'POST' });
        if (!response.ok) throw new Error(`Erro HTTP: ${response.status}`);

        const data = await response.json();
        if (data.analysis) {
            content.innerHTML = typeof marked !== 'undefined' ? marked.parse(data.analysis) : `<div class="p-4 text-slate-300 whitespace-pre-wrap">${data.analysis}</div>`;
            content.innerHTML = typeof marked !== 'undefined' ? marked.parse(data.analysis) : `<div class="whitespace-pre-wrap">${data.analysis}</div>`;
        } else {
            throw new Error(data.error || 'Resposta da IA veio vazia.');
        }
    } catch (error) {
        content.innerHTML = `<div class="p-6 text-center"><p class="text-red-400 font-bold">❌ Falha na Análise</p><p class="text-xs text-slate-500 mt-2">${error.message}</p></div>`;
    }
}
window.analyzeTaskLog = analyzeTaskLog;

// ---------------------------------------------------------------------------
// Gerenciamento de Modais Globais
// ---------------------------------------------------------------------------
function initializeModalListeners() {
    const closeBtn = document.getElementById('close-ai-modal');
    const modal = document.getElementById('aiAnalysisModal') || document.getElementById('ai-analysis-modal');

    if (closeBtn && modal) {
        closeBtn.addEventListener('click', () => {
            modal.classList.add('hidden');
            modal.style.display = 'none';
        });
    }

    // Ouvinte de clique global para o botão de análise de IA
    document.addEventListener('click', (e) => {
        const analyzeBtn = e.target.closest('.analyze-ai-btn');
        if (analyzeBtn) {
            e.preventDefault();
            const taskType = analyzeBtn.dataset.taskType || analyzeBtn.getAttribute('data-task-type');
            const taskId = analyzeBtn.dataset.taskId || analyzeBtn.getAttribute('data-task-id');
            if (typeof window.analyzeTaskLog === 'function') {
                window.analyzeTaskLog(taskType, taskId);
            }
        }
    });
}

// ---------------------------------------------------------------------------
// Gerenciamento do Modal de DR Playbook (Modo Desastre)
// ---------------------------------------------------------------------------
function initializeDRModal() {
    const drBtn = document.getElementById('drModeBtn');
    const modal = document.getElementById('dr-playbook-modal');
    const closeBtn = document.getElementById('close-dr-modal');
    const serverSelect = document.getElementById('dr-server-select');
    const generateBtn = document.getElementById('generate-dr-btn');
    const content = document.getElementById('dr-content');

    const drSnapshotContainer = document.getElementById('dr-snapshot-container');
    const drSnapshotSelect = document.getElementById('dr-snapshot-select');
    const drSnapshotSummary = document.getElementById('dr-snapshot-summary');

    let loadedSnapshots = [];

    if (!drBtn || !modal) return;

    // Abrir Modal
    drBtn.addEventListener('click', (e) => {
        e.preventDefault();
        modal.classList.remove('hidden');
        modal.style.display = 'flex';

        // Limpar estado anterior
        if (content) {
            content.classList.add('hidden');
            content.innerHTML = '';
        }

        // Popular o select de servidores
        if (serverSelect) {
            serverSelect.innerHTML = '<option value="" disabled selected>Selecione o servidor...</option>';
            if (window.serversData) {
                for (const id in window.serversData) {
                    const server = window.serversData[id];
                    const option = document.createElement('option');
                    option.value = id;
                    option.textContent = server.name;
                    serverSelect.appendChild(option);
                }
            }
        }

        if (drSnapshotContainer) drSnapshotContainer.classList.add('hidden');
        if (drSnapshotSelect) drSnapshotSelect.innerHTML = '<option value="">Carregando...</option>';
        if (drSnapshotSummary) drSnapshotSummary.innerHTML = '';
        loadedSnapshots = [];
    });

    // Fechar Modal
    const closeModal = () => {
        modal.classList.add('hidden');
        modal.style.display = 'none';
    };

    if (closeBtn) closeBtn.addEventListener('click', closeModal);
    modal.addEventListener('click', (e) => {
        if (e.target === modal) closeModal();
    });

    if (serverSelect) {
        serverSelect.addEventListener('change', async () => {
            const serverId = serverSelect.value;
            if (!serverId) return;

            if (drSnapshotContainer) drSnapshotContainer.classList.remove('hidden');
            if (drSnapshotSelect) drSnapshotSelect.innerHTML = '<option value="">Buscando histórico...</option>';
            if (drSnapshotSummary) drSnapshotSummary.innerHTML = '';

            try {
                const response = await fetch(`/ai/api/server_snapshots/${encodeURIComponent(serverId)}`);
                loadedSnapshots = await response.json();

                if (drSnapshotSelect) {
                    drSnapshotSelect.innerHTML = '';
                    if (loadedSnapshots && loadedSnapshots.length > 0) {
                        loadedSnapshots.forEach((snap, idx) => {
                            const opt = document.createElement('option');
                            opt.value = snap.id;
                            opt.textContent = `${snap.timestamp} (${snap.cpu} / ${snap.ram})`;
                            if (idx === 0) opt.selected = true;
                            drSnapshotSelect.appendChild(opt);
                        });
                        updateSnapshotSummary(loadedSnapshots[0]);
                    } else {
                        drSnapshotSelect.innerHTML = '<option value="">Nenhum snapshot encontrado (Usará padrão estático)</option>';
                        drSnapshotSummary.innerHTML = '<div class="col-span-4 text-slate-500 text-center">Nenhum snapshot coletado para este servidor ainda. O primeiro backup completo gerará um snapshot automaticamente.</div>';
                    }
                }
            } catch (err) {
                console.error("Erro ao carregar snapshots do servidor:", err);
                if (drSnapshotSelect) drSnapshotSelect.innerHTML = '<option value="">Erro ao carregar histórico</option>';
            }
        });
    }

    if (drSnapshotSelect) {
        drSnapshotSelect.addEventListener('change', () => {
            const snapId = parseInt(drSnapshotSelect.value);
            const snap = loadedSnapshots.find(s => s.id === snapId);
            if (snap) {
                updateSnapshotSummary(snap);
            }
        });
    }

    function updateSnapshotSummary(snap) {
        if (!drSnapshotSummary) return;
        drSnapshotSummary.innerHTML = `
            <div><strong>Versão PG:</strong><br><span class="text-cyan-400">${snap.pg_version || 'N/A'}</span></div>
            <div><strong>Recurso:</strong><br><span class="text-cyan-400">${snap.cpu || 'N/A'}</span></div>
            <div><strong>Memória RAM:</strong><br><span class="text-cyan-400">${snap.ram || 'N/A'}</span></div>
            <div><strong>Coleta:</strong><br><span class="text-cyan-400">${snap.timestamp}</span></div>
        `;
    }

    // Gerar Playbook
    if (generateBtn && serverSelect && content) {
        generateBtn.addEventListener('click', async () => {
            const serverId = serverSelect.value;
            if (!serverId) {
                if (typeof window.showToast === 'function') window.showToast('Por favor, selecione um servidor.', 'error');
                return;
            }

            const snapshotId = drSnapshotSelect ? drSnapshotSelect.value : null;

            generateBtn.disabled = true;
            generateBtn.textContent = 'Gerando...';

            content.classList.remove('hidden');
            content.innerHTML = '<div class="flex items-center justify-center p-8"><div class="animate-spin rounded-full h-8 w-8 border-b-2 border-red-500"></div><span class="ml-3 text-red-400 font-mono text-xs">IA gerando Playbook de Recuperação...</span></div>';

            try {
                const url = window.AI_DR_PLAYBOOK_URL_TEMPLATE || '/api/generate_dr_playbook';
                const response = await fetch(url, {
                    method: 'POST',
                    headers: {
                        'Content-Type': 'application/json',
                        'X-Requested-With': 'XMLHttpRequest'
                    },
                    body: JSON.stringify({ server_id: serverId, snapshot_id: snapshotId })
                });

                if (!response.ok) {
                    const errorData = await response.json().catch(() => ({}));
                    throw new Error(errorData.message || `Erro HTTP: ${response.status}`);
                }

                const data = await response.json();
                if (data.status === 'success' || data.playbook) {
                    const playbook = data.playbook || data.message;
                    content.innerHTML = typeof marked !== 'undefined' ? marked.parse(playbook) : `<div class="whitespace-pre-wrap font-sans text-xs text-slate-300 p-2">${playbook}</div>`;
                } else {
                    throw new Error(data.message || 'Resposta da IA veio vazia.');
                }
            } catch (error) {
                content.innerHTML = `<div class="p-6 text-center"><p class="text-red-500 font-bold">❌ Falha ao Gerar Playbook</p><p class="text-xs text-slate-400 mt-2">${error.message}</p></div>`;
            } finally {
                generateBtn.disabled = false;
                generateBtn.textContent = 'Gerar Playbook';
            }
        });
    }
}

// ---------------------------------------------------------------------------
// Inicialização — DOMContentLoaded (mais rápido que window.onload)
// ---------------------------------------------------------------------------
document.addEventListener('DOMContentLoaded', () => {
    checkAuthentication();
    initializeModalListeners();
    initializeDRModal();
});
