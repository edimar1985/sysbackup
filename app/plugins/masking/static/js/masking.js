document.addEventListener('DOMContentLoaded', function () {
    const maskingServerSelect = document.getElementById('masking_server');
    const maskingDbSelect = document.getElementById('masking_db');
    const maskingSchemaSelect = document.getElementById('masking_schema');
    const maskingTablesList = document.getElementById('masking_tables_list');
    const maskingColumnsContainer = document.getElementById('masking_columns_container');
    const addRuleBtn = document.getElementById('add_rule_btn');
    const previewMaskingBtn = document.getElementById('preview_masking_btn');
    const suggestAiBtn = document.getElementById('suggest_ai_btn');
    const policyPreviewList = document.getElementById('policy_preview_list');
    const finalMaskingForm = document.getElementById('finalMaskingForm');
    const selectedTableNameSpan = document.getElementById('selected_table_name');
    const clearPolicyBtn = document.getElementById('clear_policy_btn');

    let currentPolicy = { masking_policies: [] };
    let selectedTable = null;
    let allFetchedTables = [];
    let currentTablePage = 1;
    const tablesPerPage = 50;

    // Preenche o dropdown de servidores ao carregar a página
    if (maskingServerSelect && window.serversData) {
        maskingServerSelect.innerHTML = '<option value="" disabled selected>Selecione um servidor</option>';
        Object.values(window.serversData).forEach(s => {
            maskingServerSelect.add(new Option(s.name, s.id));
        });
    }

    const maskingMethods = [
        { value: 'fixed_value', label: 'Valor Fixo', needs_param: true, param_name: 'value', placeholder: 'Ex: MASKED' },
        { value: 'nullify', label: 'Nulo (NULL)', needs_param: false },
        { value: 'fake_name', label: 'Nome Fictício', needs_param: false },
        { value: 'pattern_replace', label: 'Padrão (ex: user_{id})', needs_param: true, param_name: 'pattern', placeholder: 'Ex: user_{id}@dev.local' },
        { value: 'random_numeric', label: 'Número Aleatório', needs_param: false }
    ];

    function renderPolicyPreview() {
        if (!policyPreviewList) return;
        policyPreviewList.innerHTML = '';
        if (currentPolicy.masking_policies.length === 0) {
            policyPreviewList.innerHTML = '<p class="text-slate-500 text-xs text-center mt-10">Nenhuma regra configurada ainda.</p>';
            return;
        }

        currentPolicy.masking_policies.forEach((policy, index) => {
            const div = document.createElement('div');
            div.className = 'bg-slate-800/80 p-2 rounded border border-slate-700/30 text-sm';

            let columnsHtml = '<ul class="mt-1 space-y-1 pl-2 border-l-2 border-slate-700/30">';
            policy.columns.forEach(col => {
                let detail = col.method;
                if (col.value) detail += `: ${col.value}`;
                if (col.pattern) detail += `: ${col.pattern}`;
                columnsHtml += `<li class="text-xs text-slate-400"><span class="text-cyan-400">${col.name}</span> <span class="text-gray-600">-></span> ${detail}</li>`;
            });
            columnsHtml += '</ul>';

            div.innerHTML = `
            <div class="flex justify-between items-center mb-1">
                <span class="font-bold text-white">${policy.table}</span>
                <button type="button" class="text-red-400 hover:text-red-300 text-xs remove-policy-btn" data-index="${index}">Remover</button>
            </div>
            ${columnsHtml}
        `;
            policyPreviewList.appendChild(div);
        });

        document.querySelectorAll('.remove-policy-btn').forEach(btn => {
            btn.addEventListener('click', (e) => {
                const idx = parseInt(e.target.dataset.index);
                currentPolicy.masking_policies.splice(idx, 1);
                renderPolicyPreview();
            });
        });
    }

    function updateTableCheckboxes() {
        const tablesInPolicy = currentPolicy.masking_policies.map(p => p.table);
        document.querySelectorAll('.table-in-policy-checkbox').forEach(cb => {
            cb.checked = tablesInPolicy.includes(cb.dataset.table);
        });
    }

    function renderTablesChunk(serverId, dbName, schemaName) {
        const startIndex = (currentTablePage - 1) * tablesPerPage;
        const endIndex = currentTablePage * tablesPerPage;
        const chunk = allFetchedTables.slice(startIndex, endIndex);

        // Remove o botão de "Carregar Mais" da renderização anterior, se existir
        const loadMoreBtnLi = document.getElementById('load_more_tables_btn_li');
        if (loadMoreBtnLi) loadMoreBtnLi.remove();

        chunk.forEach(table => {
            const li = document.createElement('li');
            li.className = "flex items-center space-x-2 p-1 hover:bg-slate-800/80 rounded group";
            li.innerHTML = `
            <input type="checkbox" class="table-in-policy-checkbox rounded text-cyan-400 focus:ring-emerald-500 bg-slate-800/60 border-slate-700/30 cursor-pointer" data-table="${table}" title="Marcar/Desmarcar da política">
            <button type="button" class="flex-grow text-left text-slate-300 hover:text-white transition-colors table-select-btn text-sm" data-table="${table}">${table}</button>
        `;
            maskingTablesList.appendChild(li);

            li.querySelector('.table-select-btn').addEventListener('click', (e) => {
                document.querySelectorAll('.table-select-btn').forEach(b => b.classList.remove('bg-blue-600', 'text-white'));
                e.target.classList.add('bg-blue-600', 'text-white');
                selectedTable = e.target.dataset.table;
                if (selectedTableNameSpan) selectedTableNameSpan.textContent = `(${selectedTable})`;
                loadColumnsForMasking(serverId, dbName, schemaName, selectedTable);
            });
        });

        updateTableCheckboxes();

        if (endIndex < allFetchedTables.length) {
            const moreLi = document.createElement('li');
            moreLi.id = 'load_more_tables_btn_li';
            moreLi.className = "text-center mt-3 mb-1";
            moreLi.innerHTML = `<button type="button" class="text-xs text-blue-400 hover:text-blue-300 font-bold uppercase transition-colors px-4 py-2 bg-blue-900/30 rounded border border-blue-500/30 w-full shadow-lg">Carregar Mais (${allFetchedTables.length - endIndex} restantes)</button>`;
            
            moreLi.querySelector('button').addEventListener('click', () => {
                currentTablePage++;
                renderTablesChunk(serverId, dbName, schemaName);
            });

            maskingTablesList.appendChild(moreLi);
        }
    }

    if (maskingServerSelect) {
        maskingServerSelect.addEventListener('change', async () => {
            if (window.populateDbDropdown) {
                window.populateDbDropdown(maskingServerSelect, maskingDbSelect, () => {
                    maskingSchemaSelect.innerHTML = '<option class="text-slate-400" value="" disabled selected>Selecione um banco</option>';
                    maskingSchemaSelect.disabled = true;
                    maskingTablesList.innerHTML = '<li class="text-slate-500 text-xs text-center mt-4">Selecione um schema.</li>';
                });
            }
        });

        maskingDbSelect.addEventListener('change', () => {
            if (window.populateSchemaDropdown) {
                window.populateSchemaDropdown(maskingServerSelect.value, maskingDbSelect.value, maskingSchemaSelect);
            }
            if (suggestAiBtn) suggestAiBtn.disabled = false;
        });

        maskingSchemaSelect.addEventListener('change', async () => {
            const serverId = maskingServerSelect.value;
            const dbName = maskingDbSelect.value;
            const schemaName = maskingSchemaSelect.value;

            maskingTablesList.innerHTML = '<li class="text-slate-400 text-xs text-center animate-pulse">Carregando tabelas...</li>';

            try {
                const response = await fetch(`/api/tables/${serverId}/${dbName}/${schemaName}`);
                const tables = await response.json();
                if (tables.error) throw new Error(tables.error);

                maskingTablesList.innerHTML = '';
                allFetchedTables = tables;
                currentTablePage = 1;
                
                if (allFetchedTables.length === 0) {
                    maskingTablesList.innerHTML = '<li class="text-slate-500 text-xs text-center mt-4">Nenhuma tabela encontrada.</li>';
                } else {
                    renderTablesChunk(serverId, dbName, schemaName);
                }
            } catch (e) {
                maskingTablesList.innerHTML = `<li class="text-red-400 text-xs text-center">${e.message}</li>`;
            }
        });

        maskingTablesList.addEventListener('change', (e) => {
            if (e.target.classList.contains('table-in-policy-checkbox')) {
                const table = e.target.dataset.table;
                if (!e.target.checked) {
                    const idx = currentPolicy.masking_policies.findIndex(p => p.table === table);
                    if (idx > -1) {
                        currentPolicy.masking_policies.splice(idx, 1);
                        renderPolicyPreview();
                        if (selectedTable === table) loadColumnsForMasking(maskingServerSelect.value, maskingDbSelect.value, maskingSchemaSelect.value, table);
                    }
                } else {
                    const btn = document.querySelector(`.table-select-btn[data-table="${table}"]`);
                    if (btn) btn.click();
                }
            }
        });
    }

    async function loadColumnsForMasking(serverId, dbName, schemaName, tableName) {
        maskingColumnsContainer.innerHTML = '<div class="flex items-center justify-center h-full"><p class="text-slate-400 animate-pulse">Carregando colunas...</p></div>';
        if (addRuleBtn) addRuleBtn.disabled = true;

        try {
            const response = await fetch(`/api/columns/${serverId}/${dbName}/${schemaName}/${tableName}`);
            const columns = await response.json();
            if (columns.error) throw new Error(columns.error);

            maskingColumnsContainer.innerHTML = '';
            columns.forEach(col => {
                const tablePolicy = currentPolicy.masking_policies.find(p => p.table === tableName);
                const colRule = tablePolicy ? tablePolicy.columns.find(c => c.name === col.name) : null;

                const isChecked = !!colRule;
                const methodValue = colRule ? colRule.method : maskingMethods[0].value;

                const div = document.createElement('div');
                div.className = 'p-3 border-b border-slate-700/30 last:border-b-0 hover:bg-slate-900/40 transition-colors';

                const methodOptions = maskingMethods.map(m => `<option value="${m.value}" ${m.value === methodValue ? 'selected' : ''}>${m.label}</option>`).join('');

                let paramValue = '';
                if (colRule) {
                    const selectedMethodDef = maskingMethods.find(m => m.value === methodValue);
                    if (selectedMethodDef && selectedMethodDef.needs_param) {
                        paramValue = colRule[selectedMethodDef.param_name] || '';
                    }
                }

                div.innerHTML = `
                <div class="flex items-center mb-2">
                    <input type="checkbox" id="col-check-${col.name}" data-col-name="${col.name}" class="mask-col-checkbox w-4 h-4 text-emerald-600 bg-slate-800/60 border-slate-700/30 rounded focus:ring-emerald-500" ${isChecked ? 'checked' : ''}>
                    <label for="col-check-${col.name}" class="ml-2 text-sm font-medium text-slate-200 cursor-pointer select-none">${col.name} <span class="text-slate-500 text-xs ml-1">(${col.type})</span></label>
                </div>
                <div class="pl-6 space-y-2 ${isChecked ? '' : 'hidden'} config-area">
                    <select data-select-for="${col.name}" class="mask-method-select w-full bg-slate-800/80 border border-slate-600/50 rounded px-2 py-1 text-xs text-white focus:ring-blue-500 focus:border-blue-500">
                        ${methodOptions}
                    </select>
                    <input type="text" data-param-for="${col.name}" value="${paramValue}" class="mask-param-input w-full bg-slate-800/80 border border-slate-600/50 rounded px-2 py-1 text-xs text-white focus:ring-blue-500 focus:border-blue-500 ${isChecked && maskingMethods.find(m => m.value === methodValue)?.needs_param ? '' : 'hidden'}" placeholder="Parâmetro...">
                </div>
            `;
                maskingColumnsContainer.appendChild(div);
            });

            maskingColumnsContainer.querySelectorAll('.mask-col-checkbox').forEach(cb => {
                cb.addEventListener('change', (e) => {
                    const configArea = e.target.closest('div').nextElementSibling;
                    if (e.target.checked) {
                        configArea.classList.remove('hidden');
                        const select = configArea.querySelector('select');
                        select.dispatchEvent(new Event('change'));
                    } else {
                        configArea.classList.add('hidden');
                    }
                });
            });

            maskingColumnsContainer.querySelectorAll('.mask-method-select').forEach(sel => {
                sel.addEventListener('change', (e) => {
                    const colName = e.target.dataset.selectFor;
                    const paramInput = maskingColumnsContainer.querySelector(`input[data-param-for="${colName}"]`);
                    const selectedMethod = maskingMethods.find(m => m.value === e.target.value);

                    if (selectedMethod.needs_param) {
                        paramInput.classList.remove('hidden');
                        paramInput.placeholder = selectedMethod.placeholder;
                    } else {
                        paramInput.classList.add('hidden');
                    }
                });
            });

            if (addRuleBtn) addRuleBtn.disabled = false;
            if (previewMaskingBtn) previewMaskingBtn.disabled = false;

        } catch (e) {
            maskingColumnsContainer.innerHTML = `<div class="flex items-center justify-center h-full"><p class="text-red-400">${e.message}</p></div>`;
        }
    }

    function getRulesFromUI() {
        if (!selectedTable) { if (window.showToast) window.showToast('Nenhuma tabela selecionada.', 'error'); return; }
        const columnRules = [];
        maskingColumnsContainer.querySelectorAll('.mask-col-checkbox:checked').forEach(checkbox => {
            const colName = checkbox.dataset.colName;
            const methodSelect = maskingColumnsContainer.querySelector(`select[data-select-for="${colName}"]`);
            const paramInput = maskingColumnsContainer.querySelector(`input[data-param-for="${colName}"]`);

            const rule = { name: colName, method: methodSelect.value, value: '', pattern: '' };
            const selectedMethod = maskingMethods.find(m => m.value === methodSelect.value);

            if (selectedMethod.needs_param) {
                if (!paramInput.value.trim()) {
                    if (window.showToast) window.showToast(`O método ${selectedMethod.label} requer um parâmetro para a coluna ${colName}.`, 'error');
                    throw new Error('Validation failed');
                }
                rule[selectedMethod.param_name] = paramInput.value.trim();
            }
            columnRules.push(rule);
        });
        return columnRules;
    }

    if (addRuleBtn) {
        addRuleBtn.addEventListener('click', () => {
            let columnRules;
            try { columnRules = getRulesFromUI(); } catch (e) { return; }
            if (columnRules.length === 0) { if (window.showToast) window.showToast('Nenhuma coluna selecionada para mascarar.', 'error'); return; }

            const existingPolicyIndex = currentPolicy.masking_policies.findIndex(p => p.table === selectedTable);
            if (existingPolicyIndex > -1) {
                currentPolicy.masking_policies[existingPolicyIndex].columns = columnRules;
            } else {
                currentPolicy.masking_policies.push({ table: selectedTable, columns: columnRules });
            }

            renderPolicyPreview();
            updateTableCheckboxes();
            if (window.showToast) window.showToast(`Regras para a tabela '${selectedTable}' atualizadas.`, 'success');
        });
    }

    const previewModal = document.getElementById('masking-preview-modal');
    const closePreviewModal = document.getElementById('close-preview-modal');
    const previewTable = document.getElementById('preview-table');

    if (previewMaskingBtn) {
        previewMaskingBtn.addEventListener('click', async () => {
            let columnRules;
            try { columnRules = getRulesFromUI(); } catch (e) { return; }

            previewMaskingBtn.disabled = true;
            previewMaskingBtn.textContent = 'Carregando...';

            try {
                const response = await fetch('/api/preview_masking', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        server_id: maskingServerSelect.value,
                        db_name: maskingDbSelect.value,
                        schema_name: maskingSchemaSelect.value,
                        table_name: selectedTable,
                        rules: columnRules || []
                    })
                });
                const result = await response.json();
                if (result.status !== 'success') throw new Error(result.message);

                const thead = previewTable.querySelector('thead');
                const tbody = previewTable.querySelector('tbody');

                let headerHtml = '<tr>';
                result.columns.forEach(col => {
                    const isMasked = columnRules ? columnRules.some(r => r.name === col) : false;
                    const colorClass = isMasked ? 'text-blue-400' : 'text-slate-400';
                    headerHtml += `<th class="px-4 py-3 text-left text-xs font-medium ${colorClass} uppercase tracking-wider">${col} ${isMasked ? '(Mask)' : ''}</th>`;
                });
                headerHtml += '</tr>';
                thead.innerHTML = headerHtml;

                let bodyHtml = '';
                result.data.forEach(row => {
                    bodyHtml += '<tr class="hover:bg-slate-800/60/30">';
                    result.columns.forEach(col => {
                        const cell = row[col];
                        const isChanged = cell.original !== cell.masked;
                        const cellContent = isChanged
                            ? `<div class="flex flex-col"><span class="text-red-400 line-through text-[10px]">${cell.original}</span><span class="text-cyan-400 font-bold">${cell.masked}</span></div>`
                            : `<span class="text-slate-300">${cell.original}</span>`;
                        bodyHtml += `<td class="px-4 py-2 whitespace-nowrap text-sm border-r border-slate-700/30 last:border-0">${cellContent}</td>`;
                    });
                    bodyHtml += '</tr>';
                });
                tbody.innerHTML = bodyHtml;

                if (previewModal) {
                    previewModal.classList.remove('hidden');
                    previewModal.classList.add('flex');
                }
            } catch (e) {
                if (window.showToast) window.showToast(`Erro no preview: ${e.message}`, 'error');
            } finally {
                previewMaskingBtn.disabled = false;
                previewMaskingBtn.textContent = 'Preview';
            }
        });
    }

    if (closePreviewModal && previewModal) {
        closePreviewModal.addEventListener('click', () => {
            previewModal.classList.add('hidden');
            previewModal.classList.remove('flex');
        });
    }

    if (suggestAiBtn) {
        suggestAiBtn.addEventListener('click', async () => {
            const serverId = maskingServerSelect.value;
            const dbName = maskingDbSelect.value;
            const schemaName = maskingSchemaSelect.value;

            if (!serverId || !dbName || !schemaName) { if (window.showToast) window.showToast('Selecione servidor, banco e schema.', 'error'); return; }

            suggestAiBtn.disabled = true;
            const originalContent = suggestAiBtn.innerHTML;
            suggestAiBtn.innerHTML = '<svg class="animate-spin h-4 w-4 mr-2" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg> Analisando...';

            try {
                const url = window.AI_MASKING_RULES_URL_TEMPLATE
                    ? window.AI_MASKING_RULES_URL_TEMPLATE
                        .replace('SERVER_ID', serverId)
                        .replace('DB_NAME', dbName)
                        .replace('SCHEMA_NAME', schemaName)
                    : `/api/suggest_masking_rules/${serverId}/${dbName}/${schemaName}`;
                const response = await fetch(url);
                const data = await response.json();

                if (data.error) throw new Error(data.error);

                if (data.masking_policies && data.masking_policies.length > 0) {
                    let addedCount = 0;
                    data.masking_policies.forEach(suggestedPolicy => {
                        const existingIndex = currentPolicy.masking_policies.findIndex(p => p.table === suggestedPolicy.table);
                        if (existingIndex > -1) {
                            suggestedPolicy.columns.forEach(col => {
                                const existingColIndex = currentPolicy.masking_policies[existingIndex].columns.findIndex(c => c.name === col.name);
                                if (existingColIndex === -1) {
                                    currentPolicy.masking_policies[existingIndex].columns.push(col);
                                    addedCount++;
                                }
                            });
                        } else {
                            currentPolicy.masking_policies.push(suggestedPolicy);
                            addedCount++;
                        }
                    });
                    renderPolicyPreview();
                    updateTableCheckboxes();
                    if (selectedTable) {
                        loadColumnsForMasking(serverId, dbName, schemaName, selectedTable);
                    }
                    if (window.showToast) window.showToast(`${addedCount} regras sugeridas pela IA foram aplicadas!`, 'success');
                } else {
                    if (window.showToast) window.showToast('A IA não encontrou colunas sensíveis óbvias para mascarar.', 'info');
                }
            } catch (error) {
                if (window.showToast) window.showToast(`Erro na IA: ${error.message}`, 'error');
            } finally {
                suggestAiBtn.disabled = false;
                suggestAiBtn.innerHTML = originalContent;
            }
        });
    }

    document.querySelectorAll('.edit-policy-btn').forEach(btn => {
        btn.addEventListener('click', (e) => {
            const id = parseInt(e.target.dataset.policyId);
            if (window.maskingPoliciesData) {
                const policy = window.maskingPoliciesData.find(p => p.id === id);
                if (policy) {
                    document.getElementById('masking_policy_name').value = policy.name;
                    document.getElementById('policy_id_input').value = policy.id;
                    try {
                        currentPolicy = JSON.parse(policy.rules);
                        renderPolicyPreview();
                        if (window.showToast) window.showToast('Política carregada para edição.', 'success');
                    } catch (err) {
                        if (window.showToast) window.showToast('Erro ao carregar regras da política.', 'error');
                    }
                }
            }
        });
    });

    if (clearPolicyBtn) {
        clearPolicyBtn.addEventListener('click', () => {
            if (confirm('Limpar todas as regras configuradas?')) {
                currentPolicy.masking_policies = [];
                document.getElementById('masking_policy_name').value = '';
                document.getElementById('policy_id_input').value = '';
                renderPolicyPreview();
                updateTableCheckboxes();
            }
        });
    }

    if (finalMaskingForm) {
        finalMaskingForm.addEventListener('submit', async function (e) {
            e.preventDefault();
            const nameInput = document.getElementById('masking_policy_name');
            const name = nameInput.value.trim();

            if (!name) { if (window.showToast) window.showToast('Nome da política é obrigatório.', 'error'); return; }
            if (currentPolicy.masking_policies.length === 0) { if (window.showToast) window.showToast('Adicione pelo menos uma regra.', 'error'); return; }

            document.getElementById('final_policy_name').value = name;
            document.getElementById('final_policy_rules').value = JSON.stringify(currentPolicy);

            const btn = document.getElementById('save_policy_btn');
            if (btn) { btn.disabled = true; btn.textContent = 'Salvando...'; }

            try {
                const formData = new FormData(finalMaskingForm);
                const response = await fetch('/add_masking_policy', { method: 'POST', body: formData });
                const result = await response.json();

                if (result.status === 'success') {
                    if (window.showToast) window.showToast(result.message, 'success');
                    setTimeout(() => location.reload(), 1000);
                } else {
                    throw new Error(result.message);
                }
            } catch (e) {
                if (window.showToast) window.showToast(e.message, 'error');
                if (btn) { btn.disabled = false; btn.textContent = 'Salvar Política'; }
            }
        });
    }

    document.querySelectorAll('.delete-policy-btn').forEach(btn => {
        btn.addEventListener('click', async function () {
            if (!confirm('Excluir esta política?')) return;
            const id = this.dataset.policyId;
            try {
                const res = await fetch(`/delete_masking_policy/${id}`, { method: 'POST' });
                const data = await res.json();
                if (data.status === 'success') location.reload();
                else if (window.showToast) window.showToast(data.message, 'error');
            } catch (err) {
                if (window.showToast) window.showToast(`Erro ao excluir: ${err.message}`, 'error');
            }
        });
    });
});