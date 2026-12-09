document.addEventListener('DOMContentLoaded', function () {
    const scheduleServerSelect = document.getElementById('schedule_server');
    const dbContainer = document.getElementById('schedule_db_container');
    const dbList = document.getElementById('schedule_db_list');
    const backupTypeDiv = document.getElementById('schedule_backup_type_div');
    const scheduleSuggestTimeBtn = document.getElementById('schedule_suggest_time_btn');
    const smartSqlOptions = document.getElementById('schedule_smart_sql_options');
    const schedulesTableBody = document.getElementById('schedulesTableBody');

    async function loadScheduleDatabases() {
        const serverId = scheduleServerSelect.value;
        if (!serverId) {
            if (dbContainer) dbContainer.classList.add('hidden');
            if (dbList) dbList.innerHTML = '<p class="text-slate-500 text-xs">Selecione um servidor.</p>';
            return;
        }

        const modeRadio = document.querySelector('.schedule-mode:checked');
        const currentMode = modeRadio ? modeRadio.value : 'logical';
        if (currentMode === 'physical' || currentMode === 'wal') {
            if (dbContainer) dbContainer.classList.add('hidden');
            return;
        }

        if (dbContainer) dbContainer.classList.remove('hidden');
        if (dbList) dbList.innerHTML = '<p class="text-slate-400 animate-pulse">Carregando...</p>';

        try {
            const response = await fetch(`/api/databases/${encodeURIComponent(serverId)}`);
            const dbs = await response.json();
            if (dbs.error) throw new Error(dbs.error);

            if (dbList) {
                dbList.innerHTML = `
                    <div class="flex items-center space-x-2 pb-2 border-b border-slate-700/50 mb-2">
                        <input type="checkbox" id="select_all_dbs" class="rounded text-emerald-500 focus:ring-emerald-500 bg-slate-700 border-slate-600">
                        <label for="select_all_dbs" class="text-sm font-medium text-slate-200 cursor-pointer">Selecionar Todos</label>
                    </div>
                `;
                dbs.forEach(dbName => {
                    const label = document.createElement('label');
                    label.className = 'flex items-center space-x-2 p-1 hover:bg-slate-800/60 rounded';
                    label.innerHTML = `<input type="checkbox" name="database_names" value="${dbName}" class="rounded db-checkbox text-emerald-500 focus:ring-emerald-500 bg-slate-700 border-slate-600"> <span class="text-slate-300">${dbName}</span>`;
                    dbList.appendChild(label);
                });

                const selectAll = document.getElementById('select_all_dbs');
                if (selectAll) {
                    selectAll.addEventListener('change', function () {
                        document.querySelectorAll('.db-checkbox').forEach(cb => {
                            cb.checked = this.checked;
                        });
                    });
                }
            }
        } catch (error) {
            if (dbList) dbList.innerHTML = `<p class="text-red-400">Erro ao carregar bases: ${error.message}</p>`;
        }
    }

    const scheduleModeRadios = document.querySelectorAll('.schedule-mode');
    scheduleModeRadios.forEach(radio => {
        radio.addEventListener('change', function () {
            if (this.value === 'physical' || this.value === 'wal') {
                if (this.value === 'physical' && backupTypeDiv) backupTypeDiv.classList.remove('hidden');
                else if (backupTypeDiv) backupTypeDiv.classList.add('hidden');
                if (dbContainer) dbContainer.classList.add('hidden');
            } else {
                if (backupTypeDiv) backupTypeDiv.classList.add('hidden');
                loadScheduleDatabases();
            }
        });
    });

    // Trigger event on load to show hidden divs properly when editing
    const checkedMode = document.querySelector('.schedule-mode:checked');
    if (checkedMode) {
        checkedMode.dispatchEvent(new Event('change'));
    }

    const backupTypeSelect = document.querySelector('select[name="backup_type"]');
    if (backupTypeSelect) {
        backupTypeSelect.addEventListener('change', function () {
            if (smartSqlOptions) {
                if (this.value === 'smart_sql_server') {
                    smartSqlOptions.classList.remove('hidden');
                } else {
                    smartSqlOptions.classList.add('hidden');
                }
            }
        });
    }

    if (scheduleServerSelect) {
        scheduleServerSelect.addEventListener('change', () => {
            if (scheduleSuggestTimeBtn) {
                if (scheduleServerSelect.value) {
                    scheduleSuggestTimeBtn.classList.remove('hidden');
                } else {
                    scheduleSuggestTimeBtn.classList.add('hidden');
                }
            }
            loadScheduleDatabases();
            if (window.updateUIForServerType) window.updateUIForServerType(scheduleServerSelect.value, 'schedule');
        });

        if (scheduleSuggestTimeBtn) {
            scheduleSuggestTimeBtn.addEventListener('click', () => {
                const serverId = scheduleServerSelect.value;
                const serverName = window.serversData[serverId]?.name || '';
                if (window.openOptimizationModalAction) window.openOptimizationModalAction(serverId, serverName, 'backup');
            });
        }
    }

    const weeklyOptions = document.getElementById('weekly_options');
    const monthlyOptions = document.getElementById('monthly_options');
    document.querySelectorAll('input[name="frequency"]').forEach(radio => {
        radio.addEventListener('change', function () {
            const isWeekly = this.value === 'weekly';
            const isMonthly = this.value === 'monthly';
            if (weeklyOptions) weeklyOptions.classList.toggle('hidden', !isWeekly);
            if (monthlyOptions) monthlyOptions.classList.toggle('hidden', !isMonthly);
        });
    });

    // --- Manipulação Robusta do Formulário de Adição de Agendamento ---
    const addScheduleForm = document.getElementById('addScheduleForm');
    if (addScheduleForm) {
        addScheduleForm.addEventListener('submit', async function (e) {
            e.preventDefault(); // Bloqueia o POST padrão do navegador imediatamente

            const form = e.target;
            const formData = new FormData(form);

            // Gerar Expressão CRON baseada na seleção da UI
            const frequency = formData.get('frequency');
            let cronExpr = '';

            if (frequency === 'interval') {
                const val = formData.get('interval_value') || 15;
                const unit = formData.get('interval_unit');
                if (unit === 'minutes') {
                    cronExpr = `*/${val} * * * *`;
                } else {
                    cronExpr = `0 */${val} * * *`;
                }
            } else {
                const time = formData.get('execute_time');
                const mode = formData.get('mode');
                if (!time && mode !== 'wal') {
                    if (window.showToast) window.showToast("Informe o horário de execução.", "error");
                    return false;
                }

                if (mode === 'wal' && !time) {
                    cronExpr = '';
                } else {
                    const [hour, minute] = time.split(':');
                    cronExpr = `${minute} ${hour} * * *`;

                    if (frequency === 'weekly') {
                        const days = Array.from(document.querySelectorAll('input[name="day_of_week"]:checked')).map(cb => cb.value);
                        if (days.length === 0) {
                            if (window.showToast) window.showToast("Selecione os dias da semana.", "error");
                            return false;
                        }
                        const pyToCron = { '0': '1', '1': '2', '2': '3', '3': '4', '4': '5', '5': '6', '6': '0' };
                        const cronDays = days.map(d => pyToCron[d] || d);
                        cronExpr = `${minute} ${hour} * * ${cronDays.join(',')}`;
                    } else if (frequency === 'monthly') {
                        const day = formData.get('day_of_month');
                        if (!day) {
                            if (window.showToast) window.showToast("Informe o dia do mês.", "error");
                            return false;
                        }
                        cronExpr = `${minute} ${hour} ${day} * *`;
                    }
                }
            }

            formData.append('cron_expression', cronExpr);

            try {
                const response = await fetch(form.action, {
                    method: 'POST',
                    body: formData
                });

                const result = await response.json();
                if (result.status === 'success') {
                    if (window.showToast) window.showToast(result.message, 'success');
                    location.reload();
                } else {
                    if (window.showToast) window.showToast(result.message, 'error');
                }
            } catch (error) {
                console.error("Erro na submissão:", error);
                if (window.showToast) window.showToast("Erro ao conectar com o servidor.", "error");
            }
        });
    }

    let currentSortKey = 'id';
    let currentSortOrder = 'asc';

    window.renderSchedulesTable = function () {
        if (!schedulesTableBody) return;
        schedulesTableBody.innerHTML = '';
        if (!window.schedulesData || window.schedulesData.length === 0) {
            schedulesTableBody.innerHTML = `<tr><td colspan="11" class="text-center py-4 text-slate-500">Nenhum agendamento encontrado.</td></tr>`;
            return;
        }

        const serverFilterElement = document.getElementById('scheduleServerFilter');
        const serverFilter = serverFilterElement ? serverFilterElement.value : 'all';

        const statusFilterElement = document.getElementById('scheduleStatusFilter');
        const statusFilter = statusFilterElement ? statusFilterElement.value : 'all';

        const modeFilterElement = document.getElementById('scheduleModeFilter');
        const modeFilter = modeFilterElement ? modeFilterElement.value : 'all';

        let filteredSchedules = window.schedulesData.filter(schedule => {
            if (serverFilter !== 'all' && schedule.server_id !== serverFilter) return false;
            if (statusFilter === 'active' && !schedule.is_active) return false;
            if (statusFilter === 'inactive' && schedule.is_active) return false;

            if (modeFilter !== 'all') {
                const schMode = (schedule.mode || 'logical').toLowerCase();
                if (modeFilter === 'logical' && schMode !== 'logical') return false;
                if (modeFilter === 'physical' && schMode !== 'physical') return false;
                if (modeFilter === 'wal' && schMode !== 'wal') return false;
            }
            return true;
        });

        if (filteredSchedules.length === 0) {
            schedulesTableBody.innerHTML = `<tr><td colspan="11" class="text-center py-4 text-slate-500">Nenhum agendamento encontrado para este filtro.</td></tr>`;
            return;
        }

        // Ordenar dados pelas colunas selecionadas
        filteredSchedules.sort((a, b) => {
            let valA = a[currentSortKey];
            let valB = b[currentSortKey];

            if (currentSortKey === 'id' || currentSortKey === 'retention_days' || currentSortKey === 'latest_backup_id') {
                valA = Number(valA || 0);
                valB = Number(valB || 0);
            } else if (currentSortKey === 'is_active') {
                valA = a.is_active ? 1 : 0;
                valB = b.is_active ? 1 : 0;
            } else {
                valA = String(valA || '').toLowerCase();
                valB = String(valB || '').toLowerCase();
            }

            if (valA < valB) return currentSortOrder === 'asc' ? -1 : 1;
            if (valA > valB) return currentSortOrder === 'asc' ? 1 : -1;
            return 0;
        });

        // Atualizar ícones visuais no cabeçalho
        document.querySelectorAll('.sort-header').forEach(header => {
            const key = header.dataset.sortKey;
            const icon = header.querySelector('.sort-icon');
            if (icon) {
                if (key === currentSortKey) {
                    icon.textContent = currentSortOrder === 'asc' ? '▲' : '▼';
                    header.classList.add('text-cyan-400');
                    header.classList.remove('text-slate-400');
                } else {
                    icon.textContent = '↕';
                    header.classList.remove('text-cyan-400');
                    header.classList.add('text-slate-400');
                }
            }
        });

        filteredSchedules.forEach(schedule => {
            const row = document.createElement('tr');
            row.className = 'hover:bg-slate-800/60/30 transition-colors even:bg-slate-800/60/10';

            const schMode = (schedule.mode || 'logical').toLowerCase();
            let modeBadge = '';
            if (schMode === 'physical') {
                modeBadge = `<span class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-xs font-semibold bg-emerald-950/80 text-emerald-400 border border-emerald-600/50 shadow-sm"><span class="w-1.5 h-1.5 rounded-full bg-emerald-400"></span>Físico</span>`;
            } else if (schMode === 'wal') {
                modeBadge = `<span class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-xs font-semibold bg-amber-950/80 text-amber-400 border border-amber-600/50 shadow-sm"><span class="w-1.5 h-1.5 rounded-full bg-amber-400"></span>WAL</span>`;
            } else {
                modeBadge = `<span class="inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-xs font-semibold bg-indigo-950/80 text-indigo-300 border border-indigo-600/50 shadow-sm"><span class="w-1.5 h-1.5 rounded-full bg-indigo-400"></span>Lógico</span>`;
            }

            const statusBadge = schedule.is_active
                ? `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-emerald-900/50 text-cyan-400 border border-emerald-700/50">Ativo</span>`
                : `<span class="inline-flex items-center px-2.5 py-0.5 rounded-full text-xs font-medium bg-slate-800/60 text-slate-400 border border-slate-700/30">Inativo</span>`;

            const toggleText = schedule.is_active ? 'Desativar' : 'Ativar';
            const toggleColor = schedule.is_active ? 'text-amber-400' : 'text-cyan-400';

            let frequencyText = 'N/A';
            if (schedule.frequency === 'weekly' && schedule.day_of_week) {
                const days = ['Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb', 'Dom'];
                const scheduledDays = schedule.day_of_week.split(',').map(d => days[parseInt(d)]).join(', ');
                frequencyText = `Semanal (${scheduledDays})`;
            } else if (schedule.frequency === 'monthly') {
                frequencyText = `Mensal (Dia ${schedule.day_of_month})`;
            }

            let executionStatusIcon = '';
            if (schedule.last_running_task_id) {
                executionStatusIcon = `<svg class="animate-spin h-4 w-4 text-blue-400" xmlns="http://www.w3.org/2000/svg" fill="none" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg>`;
            } else if (schedule.last_execution_status === 'Success') {
                executionStatusIcon = `<svg class="h-4 w-4 text-cyan-400" fill="none" stroke="currentColor" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M9 12l2 2 4-4m6 2a9 9 0 11-18 0 9 9 0 0118 0z"></path></svg>`;
            } else if (schedule.last_execution_status === 'Failed') {
                executionStatusIcon = `<svg class="h-4 w-4 text-red-400" fill="none" stroke="currentColor" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 8v4m0 4h.01M21 12a9 9 0 11-18 0 9 9 0 0118 0z"></path></svg>`;
            } else if (schedule.last_execution_status === 'Cancelled') {
                executionStatusIcon = `<svg class="h-4 w-4 text-amber-400" fill="none" stroke="currentColor" viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M18.364 18.364A9 9 0 005.636 5.636m12.728 12.728A9 9 0 015.636 5.636m12.728 12.728L5.636 5.636"></path></svg>`;
            }

            let lastExecutionLogLink = '<span class="text-slate-500">N/A</span>';
            if (schedule.latest_backup_id) {
                lastExecutionLogLink = `<a href="/download_log/${schedule.latest_backup_id}" class="text-blue-400 hover:underline">Ver Log</a>`;
            }

            let actionButtons = `
            <button data-schedule-id="${schedule.id}" class="${toggleColor} hover:underline toggle-schedule-btn">${toggleText}</button>
            <a href="/schedules/edit_schedule/${schedule.id}" class="ml-2 text-blue-400 hover:underline">Editar</a>
            <button data-schedule-id="${schedule.id}" class="ml-2 text-red-400 hover:underline delete-schedule-btn">Excluir</button>
            <button data-schedule-id="${schedule.id}" title="Executar limpeza de retenção deste agendamento agora" class="ml-2 text-amber-400 hover:underline retention-schedule-btn">Retenção</button>
        `;

            if (schedule.last_running_task_id) {
                actionButtons += `<button data-schedule-id="${schedule.id}" class="ml-2 text-red-400 hover:underline cancel-schedule-btn">Cancelar</button>`;
            } else {
                actionButtons += `<button data-schedule-id="${schedule.id}" class="ml-2 text-cyan-400 hover:underline run-schedule-btn">Executar</button>`;
            }

            if (schedule.last_execution_status === 'Failed') {
                actionButtons += `<button data-schedule-id="${schedule.id}" class="ml-2 text-blue-400 hover:underline retry-schedule-btn">Retentar</button>`;
            }

            const srvHost = schedule.server_host || (window.serversData && window.serversData[schedule.server_id] ? window.serversData[schedule.server_id].host : '');
            const srvDisplay = `
                <div class="font-medium text-slate-200 truncate max-w-[150px]">${schedule.server_name}</div>
                ${srvHost ? `<div class="text-[11px] text-slate-400 font-mono truncate max-w-[150px] flex items-center gap-1"><span class="w-1.5 h-1.5 rounded-full bg-indigo-400 inline-block flex-shrink-0"></span><span>${srvHost}</span></div>` : ''}
            `;

            row.innerHTML = `
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-500 font-mono">#${schedule.id}</td>
            <td class="px-6 py-4 text-sm max-w-xs break-words text-slate-300 font-medium">
                <div class="flex items-center space-x-2">${executionStatusIcon} <span>${schedule.name}</span></div>
            </td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300" title="${schedule.server_name}${srvHost ? ' (' + srvHost + ')' : ''}">${srvDisplay}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm">${modeBadge}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${frequencyText}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300 font-mono">${schedule.execute_time}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${schedule.retention_days ? schedule.retention_days + ' dias' : 'Infinito'}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm text-slate-300">${schedule.last_duration || 'N/A'}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm">${lastExecutionLogLink}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm font-semibold">${statusBadge}</td>
            <td class="px-6 py-4 whitespace-nowrap text-sm">${actionButtons}</td>
        `;
            schedulesTableBody.appendChild(row);
        });
    };

    window.renderSchedulesTable();

    const statusFilterElement = document.getElementById('scheduleStatusFilter');
    if (statusFilterElement) {
        statusFilterElement.addEventListener('change', function () {
            window.renderSchedulesTable();
        });
    }

    const serverFilterElement = document.getElementById('scheduleServerFilter');
    if (serverFilterElement) {
        serverFilterElement.addEventListener('change', function () {
            window.renderSchedulesTable();
        });
    }

    const modeFilterElement = document.getElementById('scheduleModeFilter');
    if (modeFilterElement) {
        modeFilterElement.addEventListener('change', function () {
            window.renderSchedulesTable();
        });
    }

    document.querySelectorAll('.sort-header').forEach(header => {
        header.addEventListener('click', function () {
            const key = this.dataset.sortKey;
            if (!key) return;
            if (currentSortKey === key) {
                currentSortOrder = currentSortOrder === 'asc' ? 'desc' : 'asc';
            } else {
                currentSortKey = key;
                currentSortOrder = 'asc';
            }
            window.renderSchedulesTable();
        });
    });

    if (schedulesTableBody) {
        schedulesTableBody.addEventListener('click', async function (e) {
            const target = e.target;
            const scheduleId = target.dataset.scheduleId;

            if (!scheduleId) return;

            let url;
            let successMessage;

            if (target.classList.contains('retry-schedule-btn')) {
                e.preventDefault();
                url = `/schedules/retry_schedule/${encodeURIComponent(scheduleId)}`;
                successMessage = 'Execução manual iniciada!';
            } else if (target.classList.contains('run-schedule-btn')) {
                e.preventDefault();
                url = `/schedules/run_schedule/${encodeURIComponent(scheduleId)}`;
                successMessage = 'Execução manual iniciada!';
            } else if (target.classList.contains('cancel-schedule-btn')) {
                e.preventDefault();
                url = `/schedules/cancel_schedule_execution/${encodeURIComponent(scheduleId)}`;
                successMessage = 'Solicitação de cancelamento enviada!';
            } else if (target.classList.contains('toggle-schedule-btn')) {
                url = `/schedules/toggle_schedule/${encodeURIComponent(scheduleId)}`;
                successMessage = 'Status alterado!';
            } else if (target.classList.contains('delete-schedule-btn')) {
                if (!confirm('Tem certeza?')) return;
                url = `/schedules/delete_schedule/${encodeURIComponent(scheduleId)}`;
                successMessage = 'Agendamento removido!';
            } else if (target.classList.contains('retention-schedule-btn')) {
                e.preventDefault();
                if (!confirm(`Deseja executar a limpeza de retenção para o agendamento #${scheduleId} agora? Backups que excederam o prazo configurado de retenção serão excluídos permanentemente.`)) return;
                url = `/schedules/run_retention/${encodeURIComponent(scheduleId)}`;
                successMessage = 'Limpeza de retenção concluída!';
            } else {
                return;
            }

            try {
                const response = await fetch(url, { method: 'POST' });
                const result = await response.json();
                if (!response.ok) {
                    throw new Error(result.message || 'Erro no servidor');
                }
                const msg = result.message || successMessage;
                if (window.showToast) window.showToast(msg, 'success');
                if (target.classList.contains('delete-schedule-btn') || target.classList.contains('retention-schedule-btn')) {
                    setTimeout(() => location.reload(), 1500);
                }
            } catch (error) {
                if (window.showToast) window.showToast(`Erro: ${error.message}`, 'error');
            }
        });
    }

    const runRetentionAllBtn = document.getElementById('runRetentionAllBtn');
    if (runRetentionAllBtn) {
        runRetentionAllBtn.addEventListener('click', async function () {
            if (!confirm('Deseja executar a rotina de retenção em TODOS os agendamentos agora? Backups que excederam o prazo configurado de retenção serão excluídos permanentemente.')) return;

            runRetentionAllBtn.disabled = true;
            const originalHTML = runRetentionAllBtn.innerHTML;
            runRetentionAllBtn.innerHTML = '<svg class="animate-spin h-4 w-4 text-amber-400 inline mr-1" viewBox="0 0 24 24"><circle class="opacity-25" cx="12" cy="12" r="10" stroke="currentColor" stroke-width="4"></circle><path class="opacity-75" fill="currentColor" d="M4 12a8 8 0 018-8V0C5.373 0 0 5.373 0 12h4zm2 5.291A7.962 7.962 0 014 12H0c0 3.042 1.135 5.824 3 7.938l3-2.647z"></path></svg> Limpando...';
            try {
                const response = await fetch('/schedules/run_retention_all', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' }
                });
                const result = await response.json();
                if (response.ok && result.status === 'success') {
                    if (window.showToast) {
                        window.showToast(result.message, 'success');
                    } else {
                        alert(result.message);
                    }
                    setTimeout(() => location.reload(), 1500);
                } else {
                    alert(result.message || 'Erro ao executar retenção global.');
                }
            } catch (err) {
                alert('Erro de conexão ao executar retenção: ' + err.message);
            } finally {
                runRetentionAllBtn.disabled = false;
                runRetentionAllBtn.innerHTML = originalHTML;
            }
        });
    }
});
