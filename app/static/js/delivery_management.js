/**
 * DroneDispatch - Delivery Management & Safe Bulk Processing Controller
 *
 * Powers clickable status dashboard cards, row checkboxes, dynamic bulk toolbar,
 * CSV export of selected records, and the Process All Deliveries modal.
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

  class DeliveryManagementController {
    constructor(config) {
      this.previewUrl = config.previewUrl;
      this.executeUrl = config.executeUrl;
      this.exportUrl = config.exportUrl;
      this.canBulkManage = Boolean(config.canBulkManage);

      this.selectedIds = new Set();
      this.previewItems = [];
      this.activeAction = 'process_all';

      this.cacheElements();
      this.bindEvents();
      this.updateBulkToolbar();
    }

    cacheElements() {
      const id = (s) => document.getElementById(s);
      this.selectAllCb = id('dm-select-all');
      this.rowCheckboxes = Array.from(document.querySelectorAll('.dm-row-checkbox'));
      this.bulkToolbar = id('dm-bulk-toolbar');
      this.bulkCountEl = id('dm-bulk-selected-count');

      // Toolbar buttons
      this.btnOpenProcessAll = id('dm-btn-process-all');
      this.btnBulkProcess = id('dm-bulk-process');
      this.btnBulkAssign = id('dm-bulk-assign');
      this.btnBulkRoutes = id('dm-bulk-routes');
      this.btnBulkRefresh = id('dm-bulk-refresh');
      this.btnBulkExport = id('dm-bulk-export');
      this.btnBulkClear = id('dm-bulk-clear');

      // Modal elements
      this.modal = id('dm-bulk-modal');
      this.modalCloseBtns = Array.from(document.querySelectorAll('.dm-modal-close'));
      this.modalStepPreview = id('dm-step-preview');
      this.modalStepRunning = id('dm-step-running');
      this.modalStepReport = id('dm-step-report');
      this.modalPreviewStats = id('dm-preview-stats');
      this.modalPreviewBody = id('dm-preview-tbody');
      this.modalSelectAll = id('dm-modal-select-all');
      this.modalErrorBox = id('dm-modal-error');
      this.actionRadios = Array.from(document.querySelectorAll('input[name="dm-bulk-action"]'));
      this.btnConfirmRun = id('dm-btn-confirm-execute');
      this.btnReloadPage = id('dm-btn-reload-console');

      // Progress & report
      this.progProcessed = id('dm-prog-processed');
      this.progSuccess = id('dm-prog-success');
      this.progWaiting = id('dm-prog-waiting');
      this.progFailed = id('dm-prog-failed');
      this.progSkipped = id('dm-prog-skipped');
      this.reportBody = id('dm-report-tbody');
      this.reportSummaryText = id('dm-report-summary-text');
    }

    bindEvents() {
      // Row checkboxes
      this.rowCheckboxes.forEach((cb) => {
        cb.addEventListener('change', () => {
          const id = parseInt(cb.value, 10);
          if (!Number.isFinite(id)) return;
          if (cb.checked) this.selectedIds.add(id);
          else this.selectedIds.delete(id);
          this.syncSelectAllCheckbox();
          this.updateBulkToolbar();
        });
      });

      if (this.selectAllCb) {
        this.selectAllCb.addEventListener('change', () => {
          const checked = this.selectAllCb.checked;
          this.rowCheckboxes.forEach((cb) => {
            cb.checked = checked;
            const id = parseInt(cb.value, 10);
            if (Number.isFinite(id)) {
              if (checked) this.selectedIds.add(id);
              else this.selectedIds.delete(id);
            }
          });
          this.updateBulkToolbar();
        });
      }

      if (this.btnBulkClear) {
        this.btnBulkClear.addEventListener('click', () => {
          this.selectedIds.clear();
          this.rowCheckboxes.forEach((cb) => { cb.checked = false; });
          if (this.selectAllCb) this.selectAllCb.checked = false;
          this.updateBulkToolbar();
        });
      }

      if (this.btnBulkExport) {
        this.btnBulkExport.addEventListener('click', () => {
          if (!this.selectedIds.size) return;
          const ids = Array.from(this.selectedIds).join(',');
          const sep = this.exportUrl.includes('?') ? '&' : '?';
          window.location.href = `${this.exportUrl}${sep}ids=${encodeURIComponent(ids)}`;
        });
      }

      // Open modal buttons
      if (this.btnOpenProcessAll) {
        this.btnOpenProcessAll.addEventListener('click', () => this.openModal('process_all', null));
      }
      if (this.btnBulkProcess) {
        this.btnBulkProcess.addEventListener('click', () => this.openModal('process_all', Array.from(this.selectedIds)));
      }
      if (this.btnBulkAssign) {
        this.btnBulkAssign.addEventListener('click', () => this.openModal('assign_drones', Array.from(this.selectedIds)));
      }
      if (this.btnBulkRoutes) {
        this.btnBulkRoutes.addEventListener('click', () => this.openModal('generate_routes', Array.from(this.selectedIds)));
      }
      if (this.btnBulkRefresh) {
        this.btnBulkRefresh.addEventListener('click', () => this.openModal('refresh_status', Array.from(this.selectedIds)));
      }

      this.modalCloseBtns.forEach((btn) => {
        btn.addEventListener('click', () => this.closeModal());
      });

      if (this.modal) {
        this.modal.addEventListener('click', (e) => {
          if (e.target === this.modal) this.closeModal();
        });
      }

      this.actionRadios.forEach((radio) => {
        radio.addEventListener('change', () => {
          if (radio.checked) {
            this.activeAction = radio.value;
            this.updateConfirmButtonLabel();
          }
        });
      });

      if (this.modalSelectAll) {
        this.modalSelectAll.addEventListener('change', () => {
          const checked = this.modalSelectAll.checked;
          if (!this.modalPreviewBody) return;
          this.modalPreviewBody.querySelectorAll('.dm-preview-cb:not(:disabled)').forEach((cb) => {
            cb.checked = checked;
          });
          this.updateConfirmButtonLabel();
        });
      }

      if (this.btnConfirmRun) {
        this.btnConfirmRun.addEventListener('click', () => this.executeSelectedBatch());
      }

      if (this.btnReloadPage) {
        this.btnReloadPage.addEventListener('click', () => window.location.reload());
      }
    }

    syncSelectAllCheckbox() {
      if (!this.selectAllCb) return;
      const total = this.rowCheckboxes.length;
      const checked = this.rowCheckboxes.filter((cb) => cb.checked).length;
      this.selectAllCb.checked = total > 0 && checked === total;
      this.selectAllCb.indeterminate = checked > 0 && checked < total;
    }

    updateBulkToolbar() {
      if (!this.bulkToolbar) return;
      const count = this.selectedIds.size;
      this.bulkToolbar.style.display = count > 0 ? 'flex' : 'none';
      if (this.bulkCountEl) this.bulkCountEl.textContent = `${count} selected`;

      if (this.canBulkManage && count > 0) {
        const selectedRows = this.rowCheckboxes.filter((cb) => cb.checked);
        const anyEligibleAssign = selectedRows.some((cb) => cb.dataset.opStatus !== 'DELIVERED' && cb.dataset.opStatus !== 'CANCELLED' && cb.dataset.opStatus !== 'IN_TRANSIT' && cb.dataset.hasAssignment !== '1');
        const anyMissingRoute = selectedRows.some((cb) => cb.dataset.opStatus !== 'DELIVERED' && cb.dataset.opStatus !== 'CANCELLED' && cb.dataset.hasRoute !== '1');
        if (this.btnBulkAssign) this.btnBulkAssign.style.display = anyEligibleAssign ? 'inline-flex' : 'none';
        if (this.btnBulkRoutes) this.btnBulkRoutes.style.display = anyMissingRoute ? 'inline-flex' : 'none';
      }
    }

    setModalStep(step) {
      if (this.modalStepPreview) this.modalStepPreview.style.display = step === 'preview' ? 'block' : 'none';
      if (this.modalStepRunning) this.modalStepRunning.style.display = step === 'running' ? 'block' : 'none';
      if (this.modalStepReport) this.modalStepReport.style.display = step === 'report' ? 'block' : 'none';
      if (this.modalErrorBox) this.modalErrorBox.style.display = 'none';
    }

    showModalError(msg) {
      if (!this.modalErrorBox) return;
      this.modalErrorBox.textContent = msg;
      this.modalErrorBox.style.display = 'block';
    }

    async openModal(defaultAction, requestIds) {
      if (!this.modal || !this.canBulkManage) return;
      this.activeAction = defaultAction || 'process_all';
      this.actionRadios.forEach((r) => { r.checked = (r.value === this.activeAction); });
      this.setModalStep('preview');
      this.modal.classList.add('is-open');
      this.modal.setAttribute('aria-hidden', 'false');

      if (this.modalPreviewBody) {
        this.modalPreviewBody.innerHTML = '<tr><td colspan="6" style="text-align:center;padding:18px;color:#806775;">Loading delivery preview…</td></tr>';
      }

      try {
        const resp = await fetch(this.previewUrl, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': getCsrfToken(),
            Accept: 'application/json',
          },
          credentials: 'same-origin',
          body: JSON.stringify(requestIds && requestIds.length ? { request_ids: requestIds } : {}),
        });
        const data = await resp.json();
        if (!resp.ok || !data.success) {
          this.showModalError(data.error || 'Could not load bulk processing preview.');
          return;
        }
        this.renderPreview(data.preview);
      } catch (err) {
        this.showModalError('Network error while loading bulk preview.');
      }
    }

    closeModal() {
      if (!this.modal) return;
      this.modal.classList.remove('is-open');
      this.modal.setAttribute('aria-hidden', 'true');
    }

    renderPreview(preview) {
      const s = preview.summary || {};
      this.previewItems = preview.items || [];

      if (this.modalPreviewStats) {
        this.modalPreviewStats.innerHTML = [
          ['Eligible', s.total_eligible || 0, 'wine'],
          ['Awaiting Review', s.awaiting_review || 0, 'neutral'],
          ['Waiting for Drone', s.waiting_for_drone || 0, 'warning'],
          ['Already Assigned', s.already_assigned || 0, 'info'],
          ['Valid Routes', s.with_valid_routes || 0, 'success'],
          ['Missing Routes', s.missing_routes || 0, 'warning'],
          ['Cannot Process', s.cannot_process || 0, 'muted'],
          ['Free Drones', s.available_drones || 0, 'success'],
        ].map(([label, val, tone]) => (
          `<div class="dm-pstat dm-pstat-${tone}">` +
          `  <div class="dm-pstat-val">${val}</div>` +
          `  <div class="dm-pstat-lbl">${escapeHtml(label)}</div>` +
          `</div>`
        )).join('');
      }

      if (this.modalPreviewBody) {
        if (!this.previewItems.length) {
          this.modalPreviewBody.innerHTML = '<tr><td colspan="6" style="text-align:center;padding:18px;color:#806775;">No deliveries match this selection.</td></tr>';
        } else {
          this.modalPreviewBody.innerHTML = this.previewItems.map((item) => {
            const checkedAttr = item.eligible ? 'checked' : '';
            const routeText = item.has_valid_route ? 'Valid' : 'Missing';
            const note = item.skip_reason ? escapeHtml(item.skip_reason) : (item.has_valid_route ? 'Ready for drone check' : 'Will generate route');
            return (
              `<tr class="${item.eligible ? '' : 'dm-row-ineligible'}">` +
              `  <td><input type="checkbox" class="dm-preview-cb" value="${item.id}" ${checkedAttr}></td>` +
              `  <td class="lt-mono"><strong>#${item.id}</strong> (${escapeHtml(item.reference)})</td>` +
              `  <td><span class="badge badge-${String(item.priority).toLowerCase()}">${escapeHtml(item.priority)}</span></td>` +
              `  <td>${escapeHtml(item.operational_label)}</td>` +
              `  <td>${routeText}</td>` +
              `  <td style="font-size:0.74rem;color:#806775;">${note}</td>` +
              `</tr>`
            );
          }).join('');

          this.modalPreviewBody.querySelectorAll('.dm-preview-cb').forEach((cb) => {
            cb.addEventListener('change', () => this.updateConfirmButtonLabel());
          });
        }
      }

      if (this.modalSelectAll) {
        this.modalSelectAll.checked = this.previewItems.some((i) => i.eligible);
      }
      this.updateConfirmButtonLabel();
    }

    getCheckedPreviewIds() {
      if (!this.modalPreviewBody) return [];
      return Array.from(this.modalPreviewBody.querySelectorAll('.dm-preview-cb:checked'))
        .map((cb) => parseInt(cb.value, 10))
        .filter((n) => Number.isFinite(n));
    }

    updateConfirmButtonLabel() {
      if (!this.btnConfirmRun) return;
      const count = this.getCheckedPreviewIds().length;
      const names = {
        process_all: 'Process Eligible',
        assign_drones: 'Assign Drones',
        generate_routes: 'Generate Routes',
        refresh_status: 'Refresh Status',
      };
      this.btnConfirmRun.textContent = `${names[this.activeAction] || 'Run'} (${count} selected)`;
      this.btnConfirmRun.disabled = count === 0;
    }

    async executeSelectedBatch() {
      const ids = this.getCheckedPreviewIds();
      if (!ids.length) {
        this.showModalError('Select at least one delivery to process.');
        return;
      }

      this.setModalStep('running');
      if (this.progProcessed) this.progProcessed.textContent = '0';
      if (this.progSuccess) this.progSuccess.textContent = '0';
      if (this.progWaiting) this.progWaiting.textContent = '0';
      if (this.progFailed) this.progFailed.textContent = '0';
      if (this.progSkipped) this.progSkipped.textContent = '0';

      try {
        const resp = await fetch(this.executeUrl, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-CSRFToken': getCsrfToken(),
            Accept: 'application/json',
          },
          credentials: 'same-origin',
          body: JSON.stringify({
            action: this.activeAction,
            request_ids: ids,
          }),
        });
        const data = await resp.json();
        if (!resp.ok || !data.success || !data.report) {
          this.setModalStep('preview');
          this.showModalError(data.error || 'Bulk processing failed.');
          return;
        }
        this.renderReport(data.report);
      } catch (err) {
        this.setModalStep('preview');
        this.showModalError('Network error during bulk processing.');
      }
    }

    renderReport(report) {
      const s = report.summary || {};
      this.setModalStep('report');

      if (this.reportSummaryText) {
        this.reportSummaryText.textContent =
          `Processed: ${s.processed || 0} • Successful: ${s.successful || 0} • Waiting for Drone: ${s.waiting_for_drone || 0} • Failed: ${s.failed || 0} • Skipped: ${s.skipped || 0}`;
      }

      if (this.reportBody) {
        this.reportBody.innerHTML = (report.items || []).map((item) => {
          const outcomeCls = {
            SUCCESS: 'dm-op-delivered',
            WAITING_FOR_DRONE: 'dm-op-waiting_for_drone',
            FAILED: 'dm-op-failed',
            SKIPPED: 'dm-op-cancelled',
          }[item.outcome] || 'dm-op-pending';
          return (
            `<tr>` +
            `  <td class="lt-mono"><strong>#${item.id}</strong></td>` +
            `  <td class="lt-mono">${escapeHtml(item.reference)}</td>` +
            `  <td><span class="dm-op-badge ${outcomeCls}">${escapeHtml(item.outcome)}</span></td>` +
            `  <td>${escapeHtml(item.drone_code || '-')}</td>` +
            `  <td style="font-size:0.78rem;">${escapeHtml(item.message || '')}</td>` +
            `</tr>`
          );
        }).join('');
      }
    }
  }

  window.DeliveryManagementController = DeliveryManagementController;
})();
