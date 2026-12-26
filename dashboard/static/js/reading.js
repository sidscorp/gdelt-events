const READING_KEY = 'gdelt-reading';
const READING_DEFAULTS = { theme: 'paper', font: 'serif', size: 'standard' };
const READING_CHOICES = {
  theme: ['paper', 'sepia', 'night'], font: ['serif', 'sans'], size: ['small', 'standard', 'large'],
};
function readReading() {
  const settings = { ...READING_DEFAULTS };
  try {
    const stored = JSON.parse(localStorage.getItem(READING_KEY));
    for (const key of Object.keys(settings)) {
      if (READING_CHOICES[key].includes(stored?.[key])) settings[key] = stored[key];
    }
  } catch (_) { /* Storage may be disabled. */ }
  // Other pages only know gdelt-dark, so it decides whether this is Night.
  try {
    const dark = localStorage.getItem('gdelt-dark');
    if (dark === '1') settings.theme = 'night';
    else if (dark === '0' && settings.theme === 'night') settings.theme = 'paper';
  } catch (_) {}
  return settings;
}

function applyReading(settings) {
  const classes = document.body.classList;
  classes.toggle('dark', settings.theme === 'night');
  classes.toggle('sepia', settings.theme === 'sepia');
  classes.toggle('reading-sans', settings.font === 'sans');
  classes.toggle('reading-small', settings.size === 'small');
  classes.toggle('reading-large', settings.size === 'large');
  for (const [name, value] of [['readingTheme', settings.theme], ['readingFont', settings.font], ['readingSize', settings.size]]) {
    const input = document.querySelector(`input[name="${name}"][value="${value}"]`);
    if (input) input.checked = true;
  }
}

function saveReading(settings) {
  applyReading(settings);
  try {
    localStorage.setItem(READING_KEY, JSON.stringify(settings));
    localStorage.setItem('gdelt-dark', settings.theme === 'night' ? '1' : '0');
  } catch (_) {}
}

(function initReadingSettings() {
  const button = document.getElementById('themeBtn');
  const dialog = document.getElementById('readingDialog');
  let settings = readReading();
  applyReading(settings);
  button.addEventListener('click', () => dialog.showModal());
  button.hidden = false;
  document.getElementById('readingClose').addEventListener('click', () => dialog.close());
  dialog.addEventListener('change', event => {
    const key = { readingTheme: 'theme', readingFont: 'font', readingSize: 'size' }[event.target.name];
    if (!key) return;
    settings = { ...settings, [key]: event.target.value };
    saveReading(settings);
  });
  document.getElementById('readingReset').addEventListener('click', () => {
    settings = { ...READING_DEFAULTS };
    saveReading(settings);
  });
})();
