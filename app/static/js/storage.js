document.addEventListener('DOMContentLoaded', function () {
    const cloudStoragesTable = document.getElementById('cloudStoragesTable');
    const addCloudStorageForm = document.getElementById('addCloudStorageForm');

    const huaweiRegions = [
        { key: "sa-brazil-1", name: "LA-Sao Paulo1 (Brasil)", endpoint: "obs.sa-brazil-1.myhuaweicloud.com" },
        { key: "na-mexico-1", name: "LA-Mexico City1", endpoint: "obs.na-mexico-1.myhuaweicloud.com" },
        { key: "la-south-2", name: "LA-Santiago", endpoint: "obs.la-south-2.myhuaweicloud.com" },
        { key: "ap-southeast-1", name: "CN-Hong Kong", endpoint: "obs.ap-southeast-1.myhuaweicloud.com" },
        { key: "ap-southeast-2", name: "AP-Bangkok", endpoint: "obs.ap-southeast-2.myhuaweicloud.com" },
        { key: "ap-southeast-3", name: "AP-Singapore", endpoint: "obs.ap-southeast-3.myhuaweicloud.com" },
        { key: "af-south-1", name: "AF-Johannesburg", endpoint: "obs.af-south-1.myhuaweicloud.com" },
        { key: "cn-north-1", name: "CN North-Beijing1", endpoint: "obs.cn-north-1.myhuaweicloud.com" },
        { key: "cn-north-4", name: "CN North-Beijing4", endpoint: "obs.cn-north-4.myhuaweicloud.com" },
        { key: "cn-south-1", name: "CN South-Guangzhou", endpoint: "obs.cn-south-1.myhuaweicloud.com" },
        { key: "cn-east-3", name: "CN East-Shanghai1", endpoint: "obs.cn-east-3.myhuaweicloud.com" },
        { key: "cn-east-2", name: "CN East-Shanghai2", endpoint: "obs.cn-east-2.myhuaweicloud.com" },
        { key: "cn-southwest-2", name: "CN Southwest-Guiyang1", endpoint: "obs.cn-southwest-2.myhuaweicloud.com" }
    ];

    const csProviderSelect = document.getElementById('cs_provider');
    const huaweiRegionDiv = document.getElementById('huawei_region_div');
    const huaweiRegionSelect = document.getElementById('cs_huawei_region_select');
    const csEndpointInput = document.getElementById('cs_endpoint');
    const csRegionInput = document.getElementById('cs_region');

    if (csProviderSelect && huaweiRegionSelect) {
        huaweiRegions.forEach(r => {
            const option = new Option(r.name, r.endpoint);
            option.dataset.regionKey = r.key;
            huaweiRegionSelect.add(option);
        });

        csProviderSelect.addEventListener('change', function () {
            if (this.value === 'HUAWEI') {
                huaweiRegionDiv.classList.remove('hidden');
            } else {
                huaweiRegionDiv.classList.add('hidden');
            }
        });

        huaweiRegionSelect.addEventListener('change', function () {
            if (this.value) {
                csEndpointInput.value = this.value;
                csRegionInput.value = this.options[this.selectedIndex].dataset.regionKey;
            }
        });
    }

    window.renderCloudStoragesTable = function () {
        if (!cloudStoragesTable) return;
        const thead = cloudStoragesTable.querySelector('thead');
        const tbody = cloudStoragesTable.querySelector('tbody');

        thead.innerHTML = `
        <tr>
            <th class="px-6 py-3 text-left text-xs font-medium text-slate-400 uppercase tracking-wider">Nome</th>
            <th class="px-6 py-3 text-left text-xs font-medium text-slate-400 uppercase tracking-wider">Provedor</th>
            <th class="px-6 py-3 text-left text-xs font-medium text-slate-400 uppercase tracking-wider">Bucket</th>
            <th class="px-6 py-3 text-left text-xs font-medium text-slate-400 uppercase tracking-wider">Endpoint</th>
            <th class="px-6 py-3 text-left text-xs font-medium text-slate-400 uppercase tracking-wider">Staging</th>
            <th class="px-6 py-3 text-left text-xs font-medium text-slate-400 uppercase tracking-wider">Ações</th>
        </tr>
        `;
        tbody.innerHTML = '';

        if (!window.cloudStoragesData || window.cloudStoragesData.length === 0) {
            tbody.innerHTML = `<tr><td colspan="6" class="text-center py-4 text-slate-500">Nenhum storage configurado.</td></tr>`;
            return;
        }

        window.cloudStoragesData.forEach(cs => {
            const row = document.createElement('tr');
            row.className = 'hover:bg-slate-800/60/30 transition-colors even:bg-slate-800/60/10';
            row.innerHTML = `
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 font-medium">${cs.name}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${cs.provider}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${cs.bucket_name}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-400 font-mono text-xs">${cs.endpoint_url || '-'}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-400 font-mono text-xs" title="${cs.staging_path || ''}"><div class="truncate max-w-[100px]">${cs.staging_path || '-'}</div></td>
            <td class="px-6 py-4 whitespace-nowrap text-sm flex items-center space-x-3">
                <a href="/cloud_storage/${cs.id}" class="text-cyan-400 hover:text-cyan-300 text-xs uppercase font-bold">Detalhes</a>
                <span class="text-gray-600">|</span>
                <button data-storage-id="${cs.id}" class="text-cyan-400 hover:text-cyan-300 test-saved-storage-btn text-xs uppercase font-bold">Testar</button>
                <span class="text-gray-600">|</span>
                <button data-storage-id="${cs.id}" data-storage-name="${cs.name}" class="text-green-400 hover:text-green-300 finops-storage-btn text-xs uppercase font-bold">FinOps (IA)</button>
                <span class="text-gray-600">|</span>
                <button data-storage-id="${cs.id}" data-storage-name="${cs.name}" class="text-yellow-400 hover:text-yellow-300 migrate-storage-btn text-xs uppercase font-bold">Migrar</button>
                <span class="text-gray-600">|</span>
                <a href="/cloud_storage/edit/${cs.id}" class="text-blue-400 hover:text-blue-300 text-xs uppercase font-bold">Editar</a>
                <span class="text-gray-600">|</span>
                <form action="/delete_cloud_storage/${cs.id}" method="POST" class="inline-block" onsubmit="return confirm('Tem certeza que deseja excluir este storage?');">
                    <button type="submit" class="text-red-400 hover:text-red-300 bg-transparent border-none p-0 cursor-pointer text-xs uppercase font-bold">Excluir</button>
                </form>
            </td>
            `;
            tbody.appendChild(row);
        });
    }
    
    window.renderCloudStoragesTable();

    const optServerName = document.getElementById('opt-server-name');
    const optContentArea = document.getElementById('opt-content-area');
    const optModal = document.getElementById('optimization-modal');
    const optLoading = document.getElementById('opt-loading');

    if (cloudStoragesTable) {
        cloudStoragesTable.addEventListener('click', async function (e) {
            if (e.target.classList.contains('finops-storage-btn')) {
                const btn = e.target;
                const storageId = btn.dataset.storageId;
                const storageName = btn.dataset.storageName;

                optServerName.textContent = `Storage: ${storageName}`;
                optContentArea.innerHTML = '<div class="text-center text-slate-500 mt-10">Iniciando análise de custos...</div>';

                const tabsContainer = document.querySelector('.opt-tab-btn')?.parentElement;
                if (tabsContainer) tabsContainer.classList.add('hidden');

                optModal.classList.remove('hidden');
                optLoading.classList.remove('hidden');

                try {
                    const url = window.AI_CLOUD_COST_URL_TEMPLATE
                        ? window.AI_CLOUD_COST_URL_TEMPLATE.replace('STORAGE_ID', encodeURIComponent(storageId))
                        : `/api/suggest_cloud_cost_optimization/${encodeURIComponent(storageId)}`;
                    const response = await fetch(url);
                    const data = await response.json();

                    if (data.status === 'success') {
                        optContentArea.innerHTML = window.simpleMarkdown(data.analysis);

                        const applyDiv = document.createElement('div');
                        applyDiv.className = 'mt-6 pt-4 border-t border-slate-700/30 flex flex-col items-center';
                        applyDiv.innerHTML = `
                        <h4 class="text-cyan-400 font-bold mb-2">Automação FinOps</h4>
                        <p class="text-slate-400 text-xs mb-3">Aplicar política de retenção baseada na análise acima?</p>
                        <div class="flex gap-2 items-center">
                            <div class="flex flex-col">
                                <label class="text-[10px] text-slate-500">Mover para IA (dias)</label>
                                <input type="number" id="finops-ia-days" value="30" class="w-20 bg-slate-800/80 border border-slate-600/50 rounded px-2 py-1 text-white text-xs">
                            </div>
                            <div class="flex flex-col">
                                <label class="text-[10px] text-slate-500">Mover para Glacier (dias)</label>
                                <input type="number" id="finops-archive-days" value="90" class="w-20 bg-slate-800/80 border border-slate-600/50 rounded px-2 py-1 text-white text-xs">
                            </div>
                            <button id="apply-finops-btn" class="mt-4 btn-gradient text-white px-4 py-2 rounded text-xs font-bold transition-colors shadow-lg">Aplicar Agora</button>
                        </div>
                        `;
                        optContentArea.appendChild(applyDiv);

                        document.getElementById('apply-finops-btn').addEventListener('click', async () => {
                            if (!confirm('Confirma a aplicação desta política de ciclo de vida no bucket? Isso pode gerar custos de transição.')) return;

                            const btnApply = document.getElementById('apply-finops-btn');
                            btnApply.disabled = true;
                            btnApply.textContent = 'Aplicando...';

                            try {
                                const res = await fetch('/api/apply_lifecycle_policy', {
                                    method: 'POST',
                                    headers: { 'Content-Type': 'application/json' },
                                    body: JSON.stringify({
                                        storage_id: storageId,
                                        ia_days: document.getElementById('finops-ia-days').value,
                                        archive_days: document.getElementById('finops-archive-days').value
                                    })
                                });
                                const resData = await res.json();
                                if (resData.status === 'success') {
                                    if (window.showToast) window.showToast(resData.message, 'success');
                                    btnApply.textContent = 'Aplicado com Sucesso!';
                                    btnApply.classList.remove('bg-emerald-600', 'hover:bg-emerald-500');
                                    btnApply.classList.add('bg-slate-700/60');
                                } else {
                                    if (window.showToast) window.showToast(resData.message, 'error');
                                    btnApply.disabled = false;
                                    btnApply.textContent = 'Aplicar Agora';
                                }
                            } catch (e) {
                                if (window.showToast) window.showToast('Erro ao aplicar política.', 'error');
                                btnApply.disabled = false;
                                btnApply.textContent = 'Aplicar Agora';
                            }
                        });
                    } else {
                        optContentArea.innerHTML = `<p class="text-red-400">Erro: ${data.message}</p>`;
                    }
                } catch (e) {
                    optContentArea.innerHTML = `<p class="text-red-400">Erro de conexão: ${e.message}</p>`;
                } finally {
                    optLoading.classList.add('hidden');
                }
            } else if (e.target.classList.contains('test-saved-storage-btn')) {
                const btn = e.target;
                const storageId = btn.dataset.storageId;
                const originalText = btn.textContent;

                btn.textContent = '...';
                btn.disabled = true;

                try {
                const response = await fetch(`/test_saved_cloud_connection/${encodeURIComponent(storageId)}`, { method: 'POST' });
                    const result = await response.json();
                    if (window.showToast) window.showToast(result.message, result.status === 'success' ? 'success' : 'error');
                } catch (error) {
                    if (window.showToast) window.showToast(`Erro de conexão: ${error.message}`, 'error');
                } finally {
                    btn.textContent = originalText;
                    btn.disabled = false;
                }
            } else if (e.target.classList.contains('migrate-storage-btn')) {
                const migrateModal = document.getElementById('migrate-storage-modal');
                const migrateSourceIdInput = document.getElementById('migrate-source-id');
                const migrateSourceNameSpan = document.getElementById('migrate-source-name');
                const migrateTargetSelect = document.getElementById('migrate-target-id');
                
                const btn = e.target;
                const sourceId = btn.dataset.storageId;
                const sourceName = btn.dataset.storageName;

                if (migrateSourceIdInput) migrateSourceIdInput.value = sourceId;
                if (migrateSourceNameSpan) migrateSourceNameSpan.textContent = sourceName;

                if (migrateTargetSelect) {
                    migrateTargetSelect.innerHTML = '<option value="" disabled selected>Selecione...</option>';
                    if (window.cloudStoragesData) {
                        window.cloudStoragesData.forEach(cs => {
                            if (String(cs.id) !== String(sourceId)) {
                                migrateTargetSelect.add(new Option(cs.name, cs.id));
                            }
                        });
                    }
                }
                if (migrateModal) migrateModal.classList.remove('hidden');
            }
        });
    }

    const closeMigrateModalBtn = document.getElementById('close-migrate-modal');
    const migrateModal = document.getElementById('migrate-storage-modal');
    if (closeMigrateModalBtn && migrateModal) {
        closeMigrateModalBtn.addEventListener('click', () => migrateModal.classList.add('hidden'));
    }

    const migrateForm = document.getElementById('migrateStorageForm');
    if (migrateForm) {
        migrateForm.addEventListener('submit', async function (e) {
            e.preventDefault();
            const formData = new FormData(migrateForm);
            try {
                const response = await fetch('/migrate_cloud_storage_schedules', { method: 'POST', body: formData });
                const result = await response.json();
                if (!response.ok) throw new Error(result.message);
                if (window.showToast) window.showToast(result.message, 'success');
                if (migrateModal) migrateModal.classList.add('hidden');
            } catch (error) {
                if (window.showToast) window.showToast(`Erro na migração: ${error.message}`, 'error');
            }
        });
    }

    const testCloudConnectionBtn = document.getElementById('testCloudConnectionBtn');
    if (testCloudConnectionBtn && addCloudStorageForm) {
        testCloudConnectionBtn.addEventListener('click', async function () {
            const originalText = testCloudConnectionBtn.textContent;
            testCloudConnectionBtn.disabled = true;
            testCloudConnectionBtn.textContent = 'Testando...';

            const formData = new FormData(addCloudStorageForm);
            try {
                const response = await fetch('/test_cloud_connection', { method: 'POST', body: formData });
                const result = await response.json();
                if (window.showToast) window.showToast(result.message, result.status === 'success' ? 'success' : 'error');
            } catch (error) {
                if (window.showToast) window.showToast(`Erro ao testar conexão: ${error.message}`, 'error');
            } finally {
                testCloudConnectionBtn.disabled = false;
                testCloudConnectionBtn.textContent = originalText;
            }
        });
    }

    if (addCloudStorageForm) {
        addCloudStorageForm.addEventListener('submit', async function (e) {
            e.preventDefault();
            const endpointInput = addCloudStorageForm.querySelector('input[name="endpoint_url"]');
            const endpoint = endpointInput ? endpointInput.value.trim() : '';
            if (endpoint && !endpoint.match(/^(http:\/\/|https:\/\/|obs:\/\/)/)) {
                if (window.showToast) window.showToast('O Endpoint URL deve começar com http://, https:// ou obs://', 'error');
                return;
            }

            const btn = document.getElementById('addCloudStorageBtn');
            if (btn) { btn.disabled = true; btn.textContent = 'Salvando...'; }

            const formData = new FormData(addCloudStorageForm);
            try {
                const response = await fetch('/add_cloud_storage', { method: 'POST', body: formData });
                const result = await response.json();
                if (!response.ok) throw new Error(result.message || 'Erro no servidor.');

                if (window.showToast) window.showToast(result.message, 'success');
                if (window.cloudStoragesData) {
                    window.cloudStoragesData.push(result.storage);
                    window.renderCloudStoragesTable();
                }
                addCloudStorageForm.reset();
            } catch (error) {
                if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error');
            } finally {
                if (btn) { btn.disabled = false; btn.textContent = 'Salvar Configuração'; }
            }
        });
    }

    // --- Lógica da Aba de Arquivos (File Manager) ---
    const fileManagerBrowser = document.getElementById('file-manager-browser');
    const refreshFilesBtn = document.getElementById('refreshFilesBtn');
    const compareCloudBtn = document.getElementById('compareCloudBtn');
    const compareModal = document.getElementById('compare-files-modal');
    const closeCompareModal = document.getElementById('close-compare-modal');
    const compareStorageSelect = document.getElementById('compare-storage-select');
    const runCompareBtn = document.getElementById('run-compare-btn');
    const compareResults = document.getElementById('compare-results');
    const compareLoading = document.getElementById('compare-loading');

    if (compareCloudBtn) {
        compareCloudBtn.addEventListener('click', () => {
            compareStorageSelect.innerHTML = '';
            if (!window.cloudStoragesData || window.cloudStoragesData.length === 0) {
                compareStorageSelect.innerHTML = '<option disabled>Nenhum storage configurado</option>';
                runCompareBtn.disabled = true;
            } else {
                window.cloudStoragesData.forEach(cs => {
                    compareStorageSelect.add(new Option(`${cs.name} (${cs.provider})`, cs.id));
                });
                runCompareBtn.disabled = false;
            }
            compareResults.classList.add('hidden');
            compareModal.classList.remove('hidden');
        });
    }

    if (closeCompareModal) {
        closeCompareModal.addEventListener('click', () => compareModal.classList.add('hidden'));
    }

    if (runCompareBtn) {
        runCompareBtn.addEventListener('click', async () => {
            const storageId = compareStorageSelect.value;
            if (!storageId) return;

            runCompareBtn.disabled = true;
            compareLoading.classList.remove('hidden');
            compareResults.classList.add('hidden');

            try {
                const response = await fetch('/api/compare_files', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ storage_id: storageId })
                });
                const data = await response.json();

                if (data.error) throw new Error(data.error);

                const formatFileItem = (f) => {
                    let metaHtml = '';
                    const stripExt = (name) => name.replace(/\.(tar\.gz|zip\.enc|bak|trn|sql|dump|tar|gz|zip|enc|backup)$/i, '');
                    const b = data.backup_metadata[f] || data.backup_metadata[stripExt(f)];
                    if (b) {
                        let statusColor = b.status === 'Success' ? 'text-emerald-400' : (b.status === 'Failed' ? 'text-red-400' : 'text-blue-400');
                        metaHtml = `
                            <div class="text-[10px] flex flex-col gap-0.5 mt-1 bg-slate-800/50 p-1.5 rounded border border-slate-700/50">
                                <span class="text-slate-400">Servidor: <span class="text-slate-300 font-medium">${b.server_name}</span></span>
                                <span class="text-slate-400">Banco: <span class="text-slate-300 font-medium">${b.database_name}</span></span>
                                <span class="text-slate-400">Tamanho: <span class="text-cyan-400 font-mono">${b.size_mb}</span></span>
                                <span class="${statusColor} font-semibold">${b.status}</span>
                            </div>
                        `;
                    }
                    return `<div class="p-2 border-b border-slate-700/30 last:border-0 hover:bg-slate-800/40 rounded transition-colors"><span class="font-medium font-mono text-xs text-slate-200 break-all">${f}</span>${metaHtml}</div>`;
                };

                ['local', 'cloud', 'both'].forEach(type => {
                    const listEl = document.getElementById(`list-${type}`);
                    const countEl = document.getElementById(`count-${type}`);
                    const fileList = data[`${type}_only`] || data[type] || [];
                    listEl.innerHTML = fileList.map(formatFileItem).join('');
                    countEl.textContent = fileList.length;
                });

                const syncBtn = document.getElementById('sync-cloud-btn');
                if (syncBtn) {
                    if (data.cloud_only && data.cloud_only.length > 0) {
                        syncBtn.classList.remove('hidden');
                        syncBtn.dataset.files = JSON.stringify(data.cloud_only);
                    } else {
                        syncBtn.classList.add('hidden');
                    }
                }

                compareResults.classList.remove('hidden');
            } catch (e) {
                if(window.showToast) window.showToast(`Erro na comparação: ${e.message}`, 'error');
            } finally {
                runCompareBtn.disabled = false;
                compareLoading.classList.add('hidden');
            }
        });
    }

    const mountServerModal = document.getElementById('mount-server-modal');
    const mountServerSelect = document.getElementById('mount-server-select');
    const mountFilenameDisplay = document.getElementById('mount-filename-display');
    const confirmMountBtn = document.getElementById('confirm-mount-btn');
    const closeMountServerModal = document.getElementById('close-mount-server-modal');
    let currentMountPath = null;

    if (closeMountServerModal) {
        closeMountServerModal.addEventListener('click', () => mountServerModal.classList.add('hidden'));
    }

    if (confirmMountBtn) {
        confirmMountBtn.addEventListener('click', () => {
            const serverId = mountServerSelect.value;
            if (!serverId) { if(window.showToast) window.showToast('Selecione um servidor.', 'error'); return; }
            mountServerModal.classList.add('hidden');
            if (typeof window.createExplorerSession === 'function') {
                window.createExplorerSession(null, currentMountPath, serverId);
            }
        });
    }

    window.openMountModal = function(path) {
        currentMountPath = path;
        if(mountFilenameDisplay) mountFilenameDisplay.textContent = path.split('/').pop();
        if(mountServerSelect) {
            mountServerSelect.innerHTML = '<option value="" disabled selected>Selecione...</option>';
            if(window.serversData) {
                for (const id in window.serversData) {
                    mountServerSelect.add(new Option(window.serversData[id].name, id));
                }
            }
        }
        if(mountServerModal) mountServerModal.classList.remove('hidden');
    }

    window.loadFileManager = async function(path = '') {
        if (!fileManagerBrowser) return;
        fileManagerBrowser.innerHTML = '<p class="text-slate-400 animate-pulse">Carregando arquivos locais...</p>';

        try {
            const response = await fetch(`/api/browse_backups?path=${encodeURIComponent(path)}`);
            const contentType = response.headers.get("content-type");
            if (!contentType || !contentType.includes("application/json")) {
                throw new Error("Sessão expirada ou rota do File Explorer inoperante (Erro 404/500).");
            }
            const data = await response.json();
            if (!response.ok) throw new Error(data.error || 'Erro no servidor');

            fileManagerBrowser.innerHTML = '';

            if (path) {
                const parentPath = path.substring(0, path.lastIndexOf('/'));
                const backDiv = document.createElement('div');
                backDiv.className = 'mb-2 pb-2 border-b border-slate-700/30';
                backDiv.innerHTML = `<a href="#" data-path="${parentPath}" class="text-yellow-400 hover:text-yellow-300 transition-colors open-fm-dir font-medium flex items-center gap-2"><svg class="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M10 19l-7-7m0 0l7-7m-7 7h18"></path></svg> Voltar</a>`;
                fileManagerBrowser.appendChild(backDiv);
            }

            if (data.items.length === 0) {
                fileManagerBrowser.innerHTML += '<p class="text-slate-500 italic p-4 text-center bg-slate-800/30 rounded border border-slate-700/30">Diretório vazio.</p>';
                return;
            }

            data.items.forEach(item => {
                const itemDiv = document.createElement('div');
                itemDiv.className = 'flex items-center justify-between p-2 rounded hover:bg-slate-800/60 group border-b border-slate-700/30 last:border-0 transition-colors';

                const icon = item.type === 'directory' ? '📁' : '📄';
                const nameHtml = item.type === 'directory'
                    ? `<a href="#" data-path="${item.path}" class="text-blue-300 hover:text-white font-bold open-fm-dir text-sm flex items-center gap-1">${icon} ${item.name}</a>`
                    : `<span class="text-slate-300 font-medium text-sm flex items-center gap-1">${icon} ${item.name}</span>`;

                let metadataHtml = '';
                if (item.backup_data) {
                    const b = item.backup_data;
                    let statusColor = b.status === 'Success' ? 'text-emerald-400' : (b.status === 'Failed' ? 'text-red-400' : 'text-blue-400');
                    metadataHtml = `
                        <div class="flex flex-wrap gap-x-4 gap-y-1 text-xs mt-1.5 ml-5 bg-slate-900/50 p-2 rounded border border-slate-700/30 w-fit">
                            <span class="text-slate-400"><i class="text-slate-500 not-italic uppercase text-[10px]">Servidor:</i> <span class="text-slate-200 font-medium">${b.server_name}</span></span>
                            <span class="text-slate-400"><i class="text-slate-500 not-italic uppercase text-[10px]">Banco:</i> <span class="text-slate-200 font-medium">${b.database_name}</span></span>
                            <span class="text-slate-400"><i class="text-slate-500 not-italic uppercase text-[10px]">Data:</i> <span class="text-slate-200">${b.created_at}</span></span>
                            <span class="text-slate-400"><i class="text-slate-500 not-italic uppercase text-[10px]">Tamanho:</i> <span class="text-cyan-400 font-mono">${b.size_mb}</span></span>
                            <span class="${statusColor} font-semibold">${b.status}</span>
                        </div>
                    `;
                }

                itemDiv.innerHTML = `
                <div class="flex-grow min-w-0 pr-4">
                    ${nameHtml}
                    ${metadataHtml}
                </div>
                <div class="flex gap-2 opacity-0 group-hover:opacity-100 transition-opacity ml-4 flex-shrink-0">
                    ${item.type === 'file' || (item.type === 'directory' && (item.name.endsWith('.dump') || item.name.endsWith('.backup'))) ? `<button data-path="${item.path}" class="text-purple-400 hover:text-purple-300 mount-file-btn text-xs uppercase font-bold bg-purple-900/30 px-2 py-1 rounded border border-purple-500/30">Montar</button>` : ''}
                    <button data-path="${item.path}" class="text-red-500 hover:text-red-400 delete-file-btn text-xs uppercase font-bold bg-red-900/30 px-2 py-1 rounded border border-red-500/30">Excluir</button>
                </div>
            `;
                fileManagerBrowser.appendChild(itemDiv);
            });
        } catch (error) {
            fileManagerBrowser.innerHTML = `<div class="p-4 bg-red-900/20 border border-red-500/30 rounded text-red-400 text-sm flex items-center gap-2"><svg class="w-5 h-5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"></path></svg> Erro: ${error.message}</div>`;
        }
    };

    if (fileManagerBrowser) {
        fileManagerBrowser.addEventListener('click', async function (e) {
            if (e.target.classList.contains('open-fm-dir') || e.target.closest('.open-fm-dir')) {
                e.preventDefault();
                const btn = e.target.classList.contains('open-fm-dir') ? e.target : e.target.closest('.open-fm-dir');
                window.loadFileManager(btn.dataset.path);
            } else if (e.target.classList.contains('mount-file-btn')) {
                e.preventDefault();
                if(typeof window.openMountModal === 'function') window.openMountModal(e.target.dataset.path);
            } else if (e.target.classList.contains('delete-file-btn')) {
                e.preventDefault();
                if (!confirm(`Tem certeza que deseja excluir permanentemente: ${e.target.dataset.path}?`)) return;

                try {
                    const response = await fetch('/api/delete_file', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ path: e.target.dataset.path })
                    });
                    const res = await response.json();
                    if (res.status === 'success') {
                        if(window.showToast) window.showToast(res.message, 'success');
                        const currentPath = e.target.dataset.path.substring(0, e.target.dataset.path.lastIndexOf('/'));
                        window.loadFileManager(currentPath);
                    } else {
                        if(window.showToast) window.showToast(res.error || 'Erro ao excluir.', 'error');
                    }
                } catch (err) {
                    if(window.showToast) window.showToast(`Erro: ${err.message}`, 'error');
                }
            }
        });

        if (refreshFilesBtn) {
            refreshFilesBtn.addEventListener('click', () => window.loadFileManager(''));
        }

        // Inicia o carregamento quando o script terminar de ser processado
        setTimeout(() => window.loadFileManager(''), 100);
    }

    const syncCloudBtn = document.getElementById('sync-cloud-btn');
    if (syncCloudBtn) {
        syncCloudBtn.addEventListener('click', async () => {
            const files = JSON.parse(syncCloudBtn.dataset.files || '[]');
            if (!files.length) return;
            if (!confirm(`Deseja baixar ${files.length} arquivo(s) da nuvem para o armazenamento local? Isso será feito em segundo plano.`)) return;

            const originalText = syncCloudBtn.textContent;
            syncCloudBtn.disabled = true;
            syncCloudBtn.textContent = 'Iniciando...';

            try {
                const response = await fetch('/api/sync_cloud_files', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ files: files })
                });
                const res = await response.json();
                if (res.status === 'success') {
                    if(window.showToast) window.showToast(res.message, 'success');
                } else {
                    if(window.showToast) window.showToast(res.error || 'Erro ao sincronizar.', 'error');
                }
            } catch (err) {
                if(window.showToast) window.showToast(`Erro: ${err.message}`, 'error');
            } finally {
                syncCloudBtn.disabled = false;
                syncCloudBtn.textContent = originalText;
            }
        });
    }
});