const clock = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Europe/Warsaw', calendar: 'gregory', numberingSystem: 'latn',
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
});
const DAY_MS = 86_400_000;

export function warsawInput(value: Date | string): string {
  const parts = Object.fromEntries(clock.formatToParts(new Date(value)).map(p => [p.type, p.value]));
  return `${parts.year.padStart(4,'0')}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
}

function candidates(local: string): number[] {
  if (!/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(local)) {
    throw new Error('Podaj poprawną datę i godzinę według czasu Warszawy.');
  }
  const wall = new Date(local + ':00Z');
  if (Number.isNaN(wall.getTime()) || wall.toISOString().slice(0,16) !== local) {
    throw new Error('Podaj poprawną datę i godzinę według czasu Warszawy.');
  }
  // Sample the real zone offset on both sides of any Warsaw clock change.
  const around = [wall.getTime() - DAY_MS, wall.getTime(), wall.getTime() + DAY_MS];
  const offsets = new Set(around.map(sample => Date.parse(warsawInput(new Date(sample)) + ':00Z') - sample));
  return [...offsets].map(offset => wall.getTime() - offset)
    .filter(instant => warsawInput(new Date(instant)) === local).sort((a,b) => a-b);
}

export function warsawInstant(local: string, occurrence: string): string {
  const options = candidates(local);
  if (!options.length) throw new Error('Ta godzina nie istnieje w Warszawie z powodu zmiany czasu.');
  if (options.length > 1 && occurrence !== '0' && occurrence !== '1') {
    throw new Error('Ta godzina występuje dwa razy. Wybierz pierwsze lub drugie wystąpienie.');
  }
  return new Date(options[options.length > 1 && occurrence === '1' ? 1 : 0]).toISOString();
}

export function warsawOccurrence(value: string): string {
  const options = candidates(warsawInput(value));
  if (options.length < 2) return '';
  const minute = Math.floor(Date.parse(value) / 60_000) * 60_000;
  const index = options.indexOf(minute);
  return index < 0 ? '' : String(index);
}
