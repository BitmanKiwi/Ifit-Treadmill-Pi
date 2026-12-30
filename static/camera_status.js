(() => {
  const labels = {
    disabled: 'OFF', idle: 'STANDBY', connecting: 'CONNECTING',
    waking: 'WAKING', ready: 'CONNECTED', starting: 'STARTING',
    recording: 'RECORDING', saving: 'SAVING', error: 'ERROR', offline: 'UNAVAILABLE'
  };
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
