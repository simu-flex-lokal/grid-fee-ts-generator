# Tarife Reichshof-Eckenhagen

Projektschicht über dem generischen Paket `grid_fee`. Sie erzeugt drei Tarifvarianten als Zeitreihe und den Bruttopreis für die anderen APs. Der Energiepreis ist in allen Varianten fest, die Varianten unterscheiden sich also nur im Netzentgelt.

| Variante | Netzentgelt | Umsetzung |
|---|---|---|
| `static` | Arbeitspreis ST | `StaticFlatMethod` aus dem Paket |
| `time_of_use` | Modul 3 § 14a: NT/ST/HT in festen Zeitfenstern (Ortszeit) | `LocalTimeOfUseMethod` in `reichshof_tariffs.py` |
| `dynamic` | Preisstufen wie Modul 3, Fensterlage täglich aus dem Signal (Residuallast) | `topn_peak_reference_day` aus dem Paket, H0-neutral kalibriert |

Alle Werte stehen in [`reichshof_2026.toml`](reichshof_2026.toml), jeweils mit Quelle.

## Ausführen

```bash
pip install -e ".[dev]"     # im Repo-Root
python examples/reichshof/reichshof_tariffs.py --energy-price 12.0
pytest examples/reichshof
```

Solange `end_price.energy_price` in der TOML `nan` ist, braucht der Lauf `--energy-price`, sonst bricht er ab.

Programmatisch, ohne TOML-Datei:

```python
from reichshof_tariffs import build_tariff_set, load_config, write_outputs

config = load_config()                      # oder ein dict mit derselben Struktur
config["end_price"]["energy_price"] = 12.0
tariffs = build_tariff_set(config)
tariffs.frames["dynamic"]                   # DataFrame je Variante
write_outputs(tariffs, "output")
```

## Ausgabe (`output/`)

- `static.csv`, `time_of_use.csv`, `dynamic.csv`: Zeitstempel (UTC), `grid_fee`, Fenster-Flags, `energy_price`, je Abgabe eine Spalte `levy_<name>`, `levies_total`, `net_price`, `vat`, `gross_price`. Alle Preise in ct/kWh.
- `gross_prices.csv`: Zeitstempel und Bruttopreis der drei Varianten nebeneinander.
- `metadata.json`: Konfiguration, feste Jahresbestandteile (Grundpreis, Modul-1-Reduktion), je Variante Mittelwerte, H0-gewichteter Mittelwert und Fensterstunden pro Tag, beim dynamischen Tarif die kalibrierten Preisstufen.

## Annahmen

- **Zeitachse:** 2025, weil das Signal (`grid_load.csv`, SMARD) aus 2025 stammt. Die Preise sind Stand 2026.
- **Signal:** Residuallast Deutschland als Platzhalter. Später die lokale Residuallast aus Objekttypen, Hochlauf oder Netzsimulation: In der TOML ändern sich dann nur `path` und `column`.
- **Kalibrierung `h0_neutral`:** Alle drei Stufen des dynamischen Tarifs werden mit demselben Faktor skaliert, bis der H25-gewichtete Mittelwert dem ST entspricht. Das Verhältnis NT/ST/HT bleibt wie in Modul 3.
- **Tagesgrenzen beim dynamischen Tarif:** Die Paketmethode bildet Tage in UTC. Ein Fenster kann deshalb nicht über 01:00 bzw. 02:00 Ortszeit hinausgehen.
