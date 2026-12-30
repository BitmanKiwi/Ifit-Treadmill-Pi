(() => {
  const labels = {
    disabled: 'OFF', idle: 'STANDBY', connecting: 'CONNECTING',
    waking: 'WAKING', ready: 'CONNECTED', starting: 'STARTING',
    recording: 'RECORDING', saving: 'SAVING', error: 'ERROR', offline: 'UNAVAILABLE'
  };
  const recordButton = document.getElementById('manual-clip');
  const stopButton = document.getElementById('manual-stop');
  const manualMessage = document.getElementById('manual-message');
  let commandPending = false;
  let latestStatus = {state:'offline'};
  function updateButtons(data) {
    if (!recordButton || !stopButton) return;
    recordButton.disabled = commandPending || data.state === 'offline' ||
      !!data.manual_pending || !!data.clip_kind || !!data.recording_uncertain;
    stopButton.disabled = commandPending || data.state === 'offline' ||
      (!data.manual_pending && data.clip_kind !== 'manual') || data.state === 'saving';
  }
  async function manualAction(endpoint) {
    commandPending = true;
    updateButtons(latestStatus);
    try {
      const response = await fetch('/api/camera/' + endpoint, {method:'POST'});
      const data = await response.json();
      if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Camera command failed');
      render(data);
      manualMessage.textContent = endpoint === 'manual-clip' ? 'Clip requested. Waiting for camera.' : 'Stop/cancel requested.';
    } catch (error) { manualMessage.textContent = error.message; }
    finally { commandPending = false; updateButtons(latestStatus); }
  }
  if (recordButton) recordButton.addEventListener('click', () => manualAction('manual-clip'));
  if (stopButton) stopButton.addEventListener('click', () => manualAction('manual-stop'));
  async function poll() {
    try {
      const response = await fetch('/api/camera/status', {cache: 'no-store'});
      if (!response.ok) throw new Error('Status unavailable');
      const data = await response.json();
      render(data);
    } catch (_) {
      render({state: 'offline', error: 'Camera service unavailable'});
    } finally { setTimeout(poll, 2000); }
  }
  function render(data) {
    latestStatus = data;
    updateButtons(data);
    if (manualMessage && !commandPending) {
      if (data.error) manualMessage.textContent = data.error;
      else if (data.clip_kind === 'manual') manualMessage.textContent = data.state === 'saving' ? 'Saving manual clip...' : data.state === 'recording' ? 'Recording manual clip...' : 'Starting manual clip...';
      else if (data.manual_pending) manualMessage.textContent = 'Manual clip pending. Waiting for camera.';
      else if (data.clip_kind === 'automatic') manualMessage.textContent = 'Automatic clip in progress.';
      else manualMessage.textContent = '';
    }
    const state = labels[data.state] ? data.state : 'offline';
    document.querySelectorAll('[data-camera-status]').forEach(el => {
      el.dataset.state = state;
      el.textContent = 'CAM: ' + labels[state];
      el.title = data.error || (data.connected ? 'Camera BLE connected' : 'Camera BLE not connected');
    });
    const detail = document.getElementById('camera-detail');
    if (detail) {
      detail.textContent = data.error || (data.next_clip_s != null ? 'Next clip in ' + data.next_clip_s + ' s' : data.connected ? 'Bluetooth link active' : 'Bluetooth link inactive');
      document.getElementById('camera-last-file').textContent = data.last_file || 'No clip saved this session';
    }
  }
  poll();
})();
