/**
 * DroneDispatch - Failed Delivery Recovery & Retry Modal Controller
 *
 * Powers the Failed Deliveries recovery dashboard card, Recover Failed Deliveries
 * preview/confirmation modal, selective or all-eligible recovery actions,
 * diagnosis refresh, and recovery report CSV export.
 * Enforces CSRF protection on all POST calls.
 */

(function () {
  'use strict';

  function getCsrfToken() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute('content') : '';
  }

  function escapeHtml(str) {
    const div = document.createElement('div');
    div.textContent = str == null ? '' : String(str);
    return div.innerHTML;
  }

  class DeliveryRecoveryController {
    constructor(config) {
      this.previewUrl = config.previewUrl;
      this.executeUrl = config.executeUrl;
      this.exportUrl = config.exportUrl;
      this.canRecover = Boolean(config.canRecover);
      this.items = [];
      this.cacheElements();
      this.bindEvents();
    }

    cacheElements() {
      const id = (s) => document.getElementById(s);
      this.btnOpen = id('dr-btn-open-recovery');
      this.modal = id('dr-recovery-modal');
      this.closeBtns = Array.from(document.querySelectorAll('.dr-modal-close'));
      this.stepPreview = id('dr-step-preview');
      this.stepRunning = id('dr-step-running');
      this.stepReport = id('dr-step-report');
      this.errorBox = id('dr-modal-error');
      this.statsEl = id('dr-preview-stats');
      this.tbody = id('dr-preview-tbody');
      this.selectAll = id('dr-select-all');
      this.btnRecoverAll = id('dr-btn-recover-all');
      this.btnRecoverSelected = id('dr-btn-recover-selected');
      this.btnRetryRoutes = id('dr-btn-retry-routes');
      this.btnReassignDrones = id('dr-btn-reassign-drones');
      this.btnRefreshDiag = id('dr-btn-refresh-diag');
      this.btnExportCsv = id('dr-btn-export-csv');
      this.btnReload = id('dr-btn-reload');
      this.reportSummary = id('dr-report-summary');
      this.reportBody = id('dr-report-tbody');
    }

    bindEvents() {
      if (this.btnOpen) this.btnOpen.addEventListener('click', () => this.openModal());
      this.closeBtns.forEach((b) => b.addEventListener('click', () => this.closeModal()));
      if (this.modal) {
        this.modal.addEventListener('click', (e) => {
          if (e.target === this.modal) this.closeModal();
        });
      }
      if (this.selectAll) {
        this.selectAll.addEventListener('change', () => {
          if (!this.tbody) return;
          this.tbody.querySelectorAll('.dr-cb:not(:disabled)').forEach((cb) => {
            cb.checked = this.selectAll.checked;
          });
          this.syncSelectedCount();
        });
      }
      if (this.btnRecoverAll) this.btnRecoverAll.addEventListener('click', () => this.runAction('recover_all', false));
      if (this.btnRecoverSelected) this.btnRecoverSelected.addEventListener('click', () => this.runAction('recover_selected', true));
      if (this.btnRetryRoutes) this.btnRetryRoutes.addEventListener('click', () => this.runAction('retry_routes', true));
      if (this.btnReassignDrones) this.btnReassignDrones.addEventListener('click', () => this.runAction('reassign_drones', true));
      if (this.btnRefreshDiag) this.btnRefreshDiag.addEventListener('click', () => this.runAction('refresh_diagnosis', false));
      if (this.btnExportCsv) {
        this.btnExportCsv.addEventListener('click', () => {
          window.location.href = this.exportUrl;
        });
      }
      if (this.btnReload) this.btnReload.addEventListener('click', () => window.location.reload());
    }

    setStep(step) {
      if (this.stepPreview) this.stepPreview.style.display = step === 'preview' ? 'block' : 'none';
      if (this.stepRunning) this.stepRunning.style.display = step === 'running' ? 'block' : 'none';
      if (this.stepReport) this.stepReport.style.display = step === 'report' ? 'block' : 'none';
      if (this.errorBox) this.errorBox.style.display = 'none';
      const showPreviewBtns = step === 'preview';
      [this.btnRecoverAll, this.btnRecoverSelected, this.btnRetryRoutes, this.btnReassignDrones, this.btnRefreshDiag].forEach((b) => {
        if (b) b.style.display = showPreviewBtns ? 'inline-flex' : 'none';
      });
      if (this.btnReload) this.btnReload.style.display = step === 'report' ? 'inline-flex' : 'none';
    }

    showError(msg) {
      if (!this.errorBox) return;
      this.errorBox.textContent = msg;
      this.errorBox.style.display = 'block';
    }

    async openModal() {
      if (!this.modal || !this.canRecover) return;
      this.setStep('preview');
      this.modal.classList.add('is-open');
      this.modal.setAttribute('aria-hidden', 'false');
      if (this.tbody) {
        this.tbody.innerHTML = '<tr><td colspan="9" style="text-align:center;padding:18px;color:#806775;">Diagnosing failed deliveries…</td></tr>';
      }

      try {
        const resp = await fetch(this.previewUrl, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrfToken(), Accept: 'application/json' },
          credentials: 'same-origin',
          body: JSON.stringify({}),
        });
        const data = await resp.json();
        if (!resp.ok || !data.success) {
          this.showError(data.error || 'Could not load failure diagnosis preview.');
          return;
        }
        this.renderPreview(data.preview);
      } catch (err) {
        this.showError('Network error while diagnosing failed deliveries.');
      }
    }

    closeModal() {
      if (!this.modal) return;
      this.modal.classList.remove('is-open');
      this.modal.setAttribute('aria-hidden', 'true');
    }

    renderPreview(preview) {
      const s = preview.summary || {};
      this.items = preview.items || [];

      if (this.statsEl) {
        this.statsEl.innerHTML = [
          ['Total Failed', s.total_failed || 0],
          ['Recoverable', s.recoverable || 0],
          ['Manual Review', s.manual_intervention || 0],
          ['Weather Hold', s.weather_hold || 0],
          ['Free Drones', s.available_drones || 0],
          ['Max Retries', s.max_retries || 3],
        ].map(([lbl, val]) => (
          `<div class="dm-pstat"><div class="dm-pstat-val">${val}</div><div class="dm-pstat-lbl">${escapeHtml(lbl)}</div></div>`
        )).join('');
      }

      if (this.tbody) {
        if (!this.items.length) {
          this.tbody.innerHTML = '<tr><td colspan="9" style="text-align:center;padding:24px;color:#16845B;font-weight:700;">✅ No failed deliveries require recovery right now.</td></tr>';
        } else {
          this.tbody.innerHTML = this.items.map((item) => {
            const eligBadge = item.requires_manual_intervention
              ? '<span class="dm-op-badge dm-op-failed">Manual Review</span>'
              : (item.is_eligible
                  ? '<span class="dm-op-badge dm-op-delivered">Eligible</span>'
                  : '<span class="dm-op-badge dm-op-waiting_for_drone">Hold</span>');
            return (
              `<tr>` +
              `  <td><input type="checkbox" class="dr-cb" value="${item.id}" ${item.is_eligible ? 'checked' : ''}></td>` +
              `  <td class="lt-mono"><strong>#${item.id}</strong><br><span style="font-size:0.68rem;color:#806775;">${escapeHtml(item.reference)}</span></td>` +
              `  <td style="font-size:0.72rem;">${escapeHtml(item.pickup_label)}<br>→ ${escapeHtml(item.destination_label)}</td>` +
              `  <td><span class="badge badge-${String(item.priority).toLowerCase()}">${escapeHtml(item.priority)}</span></td>` +
              `  <td class="lt-mono" style="font-size:0.72rem;">${escapeHtml(item.drone_code || 'Unassigned')}<br>${item.route_distance_km != null ? `${item.route_distance_km.toFixed(2)} km` : 'No route'}</td>` +
              `  <td style="font-size:0.73rem;"><strong>${escapeHtml(item.failure_label)}</strong><br><span style="color:#806775;">${escapeHtml(item.failure_detail)}</span></td>` +
              `  <td class="lt-mono" style="font-size:0.69rem;">${escapeHtml(item.failure_timestamp || '-')}<br>Retry ${item.retry_count}/${item.max_retries}</td>` +
              `  <td>${eligBadge}</td>` +
              `  <td style="font-size:0.72rem;color:#590D2B;">${escapeHtml(item.recommended_action)}</td>` +
              `</tr>`
            );
          }).join('');

          this.tbody.querySelectorAll('.dr-cb').forEach((cb) => {
            cb.addEventListener('change', () => this.syncSelectedCount());
          });
        }
      }
      this.syncSelectedCount();
    }

    getSelectedIds() {
      if (!this.tbody) return [];
      return Array.from(this.tbody.querySelectorAll('.dr-cb:checked'))
        .map((cb) => parseInt(cb.value, 10))
        .filter((n) => Number.isFinite(n));
    }

    syncSelectedCount() {
      const sel = this.getSelectedIds().length;
      if (this.btnRecoverSelected) {
        this.btnRecoverSelected.textContent = `Recover Selected (${sel})`;
        this.btnRecoverSelected.disabled = sel === 0;
      }
      if (this.btnRetryRoutes) this.btnRetryRoutes.disabled = sel === 0;
      if (this.btnReassignDrones) this.btnReassignDrones.disabled = sel === 0;
      if (this.btnRecoverAll) this.btnRecoverAll.disabled = this.items.length === 0;
    }

    async runAction(action, requireSelected) {
      const ids = requireSelected ? this.getSelectedIds() : null;
      if (requireSelected && (!ids || !ids.length)) {
        this.showError('Select at least one failed delivery first.');
        return;
      }
      this.setStep('running');

      try {
        const resp = await fetch(this.executeUrl, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-CSRFToken': getCsrfToken(), Accept: 'application/json' },
          credentials: 'same-origin',
          body: JSON.stringify(ids ? { action, request_ids: ids } : { action }),
        });
        const data = await resp.json();
        if (!resp.ok || !data.success || !data.report) {
          this.setStep('preview');
          this.showError(data.error || 'Recovery execution failed.');
          return;
        }
        this.renderReport(data.report);
      } catch (err) {
        this.setStep('preview');
        this.showError('Network error during recovery execution.');
      }
    }

    renderReport(report) {
      const s = report.summary || {};
      this.setStep('report');
      if (this.reportSummary) {
        this.reportSummary.textContent =
          `Selected: ${s.total_selected || 0} • Processed: ${s.processed || 0} • Recovered: ${s.recovered || 0} • Waiting for Drone: ${s.waiting_for_drone || 0} • Still Failed: ${s.still_failed || 0} • Skipped: ${s.skipped || 0} • Manual Review: ${s.manual_intervention || 0}`;
      }
      if (this.reportBody) {
        this.reportBody.innerHTML = (report.items || []).map((item) => {
          const badgeCls = {
            RECOVERED: 'dm-op-delivered',
            WAITING_FOR_DRONE: 'dm-op-waiting_for_drone',
            STILL_FAILED: 'dm-op-failed',
            MANUAL_INTERVENTION: 'dm-op-failed',
            SKIPPED: 'dm-op-cancelled',
            DIAGNOSED: 'dm-op-under_review',
          }[item.outcome] || 'dm-op-pending';
          return (
            `<tr>` +
            `  <td class="lt-mono"><strong>#${item.id}</strong></td>` +
            `  <td class="lt-mono">${escapeHtml(item.reference)}</td>` +
            `  <td><span class="dm-op-badge ${badgeCls}">${escapeHtml(item.outcome)}</span></td>` +
            `  <td>${escapeHtml(item.drone_code || '-')}</td>` +
            `  <td style="font-size:0.78rem;">${escapeHtml(item.message || '')}</td>` +
            `</tr>`
          );
        }).join('');
      }
    }
  }

  window.DeliveryRecoveryController = DeliveryRecoveryController;
})();
