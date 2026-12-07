# Retencja pierwszego wydania — poprawka do PR #72

Baza sprawdzona 7.12.2026: `005a69b0b5c1b6dfefa68817f9c8df10a738a9b5`.
Osobny PR kierowany do `integration/crm-main-20261118`; bez zmiany main,
oryginalnego kandydata, konfiguracji lub działającej produkcji.

## Prześledzone ścieżki workera

| Wywołanie | Czynność retencji |
|---|---|
| `main` → godzinowe `maintain_meta_once` → `expire_content` | Czyści treść wiadomości starszych niż 30 dni, usuwa wiadomości starsze niż 90 dni oraz wygasłe stany OAuth. |
| `main` → godzinowe `maintain_meta_once` → `maintenance` | Czyści payload zakończonego inboxu po 7 dniach, usuwa jego zakończone rekordy po 90 dniach. |
| `main` → `process_meta_once` → minutowe `maintenance` | Ta sama retencja inboxu; ta ścieżka również wymaga blokady. |
| `process_native_once` → `tick` | Planowanie i przypomnienia; natywna retencja ma tylko endpoint podglądu, bez automatycznego usuwania. |
| `process_google_once` / utrzymanie poświadczeń Meta | Osobne operacje integracji i weryfikacji poświadczeń; nie nadają zgody na retencję danych CRM. |

Wspólna bramka `worker_control.retention_allowed` wymaga jawnego
`DATA_RETENTION_ENABLED=true` i braku pauzy. Brak flagi, pusta wartość,
`false` lub nieprawidłowa wartość blokują retencję. `META_ENABLED` nie
udziela ani nie odbiera tej zgody. Profil pierwszego wydania pozostawia
flagę nieustawioną albo `false`; poprawka nigdzie nie włącza jej automatycznie.

Bramka działa wewnątrz obu funkcji wykonujących retencję, również przy
bezpośrednim wywołaniu. Diagnostyka inboxu nadal może odczytywać liczniki
i zgłaszać ostrzeżenia, bez zapisu/commit retencji przy wyłączonej fladze.
Obie ścieżki workera sprawdzają pauzę również przy bezpośrednim wywołaniu,
przed otwarciem sesji bazy. Obsługiwane są `WORKER_PAUSED` i istniejący plik
pauzy; nieprawidłowa wartość pauzy blokuje pracę. Pauza nie anuluje transakcji,
która została już rozpoczęta; nie zastępuje produkcyjnego handoff procesów.

Podpisane żądania prywatności, usunięcia wiadomości przez dostawcę i cofnięcia
autoryzacji mają odrębne istniejące mechanizmy; nie są okresową retencją workera.
Nie zmieniono ich ani innych integracji w tej poprawce.

## Dowody

Nowy test przed poprawką odtworzył czyszczenie/usuwanie danych syntetycznych
przy braku flagi i `META_ENABLED=false`. Testy po poprawce porównują całe
syntetyczne rekordy oraz obserwują SQL: bez zgody brak INSERT/UPDATE/DELETE
w funkcjach retencji; z jawną zgodą obowiązują dotychczasowe progi oraz
ochrona failed/pending inboxu. Osobno sprawdzają obie ścieżki workera i pauzę.

Istniejące testy zatwierdzonej retencji otrzymują lokalnie jawną flagę;
nie włączono jej globalnie w fixture ani workflow. CI używa izolowanej bazy
PostgreSQL 17 i danych syntetycznych. Końcowy SHA i wyniki przebiegów należy
sprawdzić w opisie tego PR. Bez zmian migracji, zależności, workflow, sekretów,
produkcji, wysyłek i płatnego API. Pozostałe warunki wydania PR #72 pozostają
osobnym odbiorem; ta poprawka nie oznacza GO dla produkcji.
