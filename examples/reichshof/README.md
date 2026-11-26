# Tarife Reichshof-Eckenhagen

Projektschicht über dem generischen Paket `grid_fee`. Sie erzeugt drei Tarifvarianten als Zeitreihe und den Bruttopreis für die anderen APs. Der Energiepreis ist ein fester Wert aus der TOML und in allen Varianten gleich. Die Varianten unterscheiden sich also nur im Netzentgelt.

| Variante | Netzentgelt | Umsetzung |
|---|---|---|
| `static` | Arbeitspreis ST | `StaticFlatMethod` aus dem Paket |
| `time_of_use` | Modul 3 § 14a: NT/ST/HT in festen Zeitfenstern (Ortszeit) | `LocalTimeOfUseMethod` in `reichshof_tariffs.py` |
| `dynamic` | Preisstufen wie Modul 3, Fensterlage täglich aus den Day-Ahead-Preisen (OEDS) | `topn_peak_reference_day` aus dem Paket, H0-neutral kalibriert |

Alle Werte stehen in [`reichshof_2026.toml`](reichshof_2026.toml), jeweils mit Quelle.

## Ausführen

```bash
pip install -e ".[dev,oeds]"     # im Repo-Root
python examples/reichshof/reichshof_tariffs.py                       # Signal aus dem OEDS
python examples/reichshof/reichshof_tariffs.py --energy-price 12.0   # Energiepreis aus der TOML überschreiben
pytest examples/reichshof                                            # ohne Datenbank; OEDS_LIVE=1 für den Live-Test
```

Programmatisch, ohne TOML-Datei:

```python
from reichshof_tariffs import build_tariff_set, load_config, write_outputs

config = load_config()                      # oder ein dict mit derselben Struktur
config["end_price"]["energy_price"] = 12.0
tariffs = build_tariff_set(config)          # optional dynamic_signal=... statt der Signalquelle
tariffs.frames["dynamic"]                   # DataFrame je Variante
write_outputs(tariffs, "output")
```

## Ausgabe (`output/`)

- `static.csv`, `time_of_use.csv`, `dynamic.csv`: Zeitstempel (UTC), `grid_fee`, Fenster-Flags, `energy_price`, je Abgabe eine Spalte `levy_<name>`, `levies_total`, `net_price`, `vat`, `gross_price`. Alle Preise in ct/kWh.
- `gross_prices.csv`: Zeitstempel und Bruttopreis der drei Varianten nebeneinander.
- `metadata.json`: Konfiguration, feste Jahresbestandteile (Grundpreis, Modul-1-Reduktion), je Variante Mittelwerte, H0-gewichteter Mittelwert und Fensterstunden pro Tag, beim dynamischen Tarif die kalibrierten Preisstufen.

## Annahmen

- **Energiepreis:** fest 18,80 ct/kWh netto (Beschaffung, Vertrieb, Marge). Zurückgerechnet aus dem Arbeitspreis der Grundversorgung der AggerEnergie (28,90 ct/kWh netto, Preisstand 01.01.2026) abzüglich Netzentgelt ST und Abgaben; die Rechnung steht in der TOML. Statischer Tarif brutto damit 34,39 ct/kWh wie im Preisblatt. Ein Wechseltarif läge niedriger (BDEW 2026: rund 15,4 ct/kWh für Beschaffung und Vertrieb).
- **Zeitachse:** 2025, das letzte vollständige Jahr mit Day-Ahead-Preisen. Die Preise sind Stand 2026.
- **Signal:** ENTSO-E Day-Ahead-Preise DE_LU über `grid_fee.oeds.OEDSConnector`. Bis 30.09.2025 Stundenwerte, die für alle vier Viertelstunden gelten, danach Viertelstundenwerte. Ein anderes Signal (z. B. eine Residuallast) geht per `type = "csv"` oder `dynamic_signal=...`.
- **Kalibrierung `h0_neutral`:** Alle drei Stufen des dynamischen Tarifs werden mit demselben Faktor skaliert, bis der H25-gewichtete Mittelwert dem ST entspricht. Das Verhältnis NT/ST/HT bleibt wie in Modul 3.
- **Tagesgrenzen beim dynamischen Tarif:** Die Paketmethode bildet Tage in UTC. Ein Fenster kann deshalb nicht über 01:00 bzw. 02:00 Ortszeit hinausgehen.
