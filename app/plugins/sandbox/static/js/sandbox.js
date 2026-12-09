document.addEventListener('DOMContentLoaded', () => {
    const triggerBtn = document.getElementById('triggerSandboxBtn');
    if (triggerBtn) {
        triggerBtn.addEventListener('click', async () => {
            const originalText = triggerBtn.textContent;
            triggerBtn.disabled = true;
            triggerBtn.textContent = 'Iniciando...';
            
            try {
                const res = await fetch('/sandbox/trigger', { method: 'POST' });
                const data = await res.json();
                
                if (data.status === 'success') {
                    if (window.showToast) window.showToast(data.message, 'success');
                    setTimeout(() => location.reload(), 1500);
                } else {
                    if (window.showToast) window.showToast(data.message, 'error');
                    else alert(data.message);
                }
            } catch (e) {
                if (window.showToast) window.showToast(`Erro: ${e.message}`, 'error');
                else alert(`Erro: ${e.message}`);
            } finally {
                triggerBtn.disabled = false;
                triggerBtn.textContent = originalText;
            }
        });
    }
});