# Pivot Graph & Evidence Habitat Atlas

Consult when ordinary web search stalls or when a case depends on a regional
registry, historical archive, or specialist photo ecosystem. Never preload for
a simple `Lookup`.

Think like a **record producer**, not a search-bar user: *Who legally,
commercially, or obsessively produces this exact artifact, and where do they
publish it outside general web SEO?*

## 1. High-Yield Entity Pivot Graph

| Starting Clue | Highest-Gain Next Pivots | Executable Helper |
|---|---|---|
| **Image / Video** | EXIF/XMP/PNG chunks/trailing bytes/multi-frame → Grid + 1:1 crop + perspective rectify of blurred signs → Multi-transform QR/barcode sweep → OSM Overpass topology intersection → Sun shadow chrono-geo math | `media_forensics.py`, `visual_ops.py`, `overpass_compiler.py`, `geo_solver.py` |
| **Domain / URL** | IANA RDAP dates/registrar → DoH TXT (`SPF`/`DMARC`/verification tokens) → `crt.sh` CT historical subdomains & SAN clusters → Live TLS SAN neighbors → Wayback CDX `match=prefix` or `match=domain` for deleted paths & former branding | `osint_probe.py domain`, `osint_probe.py wayback-cdx` |
| **Historical Fact / Old Era** | Identify former legal name / former domain first → Wayback CDX filtered by `--from YYYY --to YYYY` → National digital newspaper archives → Municipal PDF minutes (`filetype:pdf`) → Historical satellite imagery | `osint_probe.py wayback-cdx`, `osint_probe.py entity` |
| **Company / Org** | GLEIF LEI (global legal ID + former names + headquarters) → National corporate registry → SEC EDGAR / regulator filings → OpenSanctions / OCCRP Aleph → Procurement & patent records | `osint_probe.py entity` |
| **Public Account / Handle** | Exact handle across niche platforms (GitHub/GitLab/forums/commits) → Avatar perceptual hash (`dHash`/`aHash`) comparison → Bio URLs, timezone activity cadence, archived profiles | `media_forensics.py compare`, `osint_probe.py wayback-cdx` |
| **Transit / Vehicle / Infrastructure** | Regional plate prefix table → Enthusiast fleet-number photo databases (trams, buses, trains, aircraft tail numbers, IMO/MMSI vessels) → Municipal procurement tenders | Specialist habitats below |

## 2. Regional Evidence Habitats (Beyond Generic Search)

| Region | Corporate & Official Registries | Maps, Orthophotos & Street Imagery | Archives & Media |
|---|---|---|---|
| **UK** | Companies House API, Charity Commission, The Gazette, Land Registry | Ordnance Survey, Google Street View, Mapillary | British Newspaper Archive, UK Web Archive, Hansard |
| **EU (General / PL / DE / FR)** | BRIS (EU Business Registers), KRS (PL), Handelsregister (DE), INSEE/Infogreffe (FR), North Data | Geoportal.gov.pl (PL orthophotos/cadastre), IGN Géoportail (FR), TIM-online (DE), Mapillary, KartaView | Europeana, Gallica (BnF), Polona (PL), Deutsche Digitale Bibliothek |
| **US** | SEC EDGAR, OpenCorporates, State SOS portals, CourtListener / RECAP, ProPublica Nonprofit Explorer | USGS EarthExplorer / TopoView, county GIS parcels, Google Earth Pro Historical | Chronicling America (LoC), Wayback Machine, Federal Register |
| **China (CN)** | 国家企业信用信息公示系统 (GSXT), 企查查/天眼查 (aggregate leads — verify against GSXT), 中国裁判文书网, 巨潮资讯网 (listed filings) | 百度地图全景 (historical street view!), 高德地图, 天地图 (Tianditu) | 国家图书馆民国/报刊库, 政府门户公开文件 |
| **Japan (JP)** | 国税庁 法人番号公表サイト (NTA Corporate Number), EDINET | 国土地理院地图 (GSI Maps — historical aerials back to 1940s!), Google Street View | 国立国会図書館デジタルコレクション (NDL Digital) |
| **Russia / CIS** | EGRUL / FNS, Spark/Rusprofile (leads) | Yandex Panorama (essential where Google Street View is absent), 2GIS, Wikimapia | PastVu (geotagged historical photos!), LiveJournal archives |

## 3. Specialist Producer Habitats (The Top-1% Secret Weapons)

- **Historical Ground-Level Photos:** `PastVu` (geotagged historical street photos), `Wikimedia Commons` (category & coordinate search), `Flickr` (geotagged + camera EXIF), `Geograph` (UK/IE/DE square-by-square photo coverage), `Mapillary` / `KartaView` (dated crowdsourced street frames).
- **Enthusiast Transport Databases (often beat Google 100:1 for fleet numbers & eras):**
  - Buses/Trams/Trolleys: `PhotoTrans` (EU/PL), `TransPhoto` (global trams/trolleybuses), `BusPhoto`.
  - Rail: `RailGallery`, `TrainPix`, `OpenRailwayMap` (electrification, gauge, signaling!).
  - Aviation: `ADS-B Exchange`, `JetPhotos`, `Planespotters.net`, `Flightradar24`.
  - Maritime: `Equasis` (vessel ownership/history), `ShipSpotting`, `MarineTraffic` / `VesselFinder` (AIS).
- **Historical Earth Observation (Construction / Demolition / Seasonal Verification):**
  - `Copernicus Browser` (Sentinel-2 multi-year 10m imagery — free, exact dates), `NASA Worldview`, `USGS EarthExplorer` (Landsat), `Google Earth Pro` historical slider, national orthophoto portals (often 10–25 cm resolution!).
- **Geolocation Technical Identification Guides:**
  - `Plonk It` & `GeoHints` (bollards, utility poles, road lines, guardrails, sign fonts, license plates, street signs by country), `PeakFinder` / `PeakVisor` (mountain skyline ridge verification).
- **Cross-Asset Web Infrastructure:**
  - `crt.sh` (CT logs), `BGP.tools` / `RIPEstat` (ASN & prefix ownership), `URLScan.io` (rendered DOM, outgoing links, favicon hashes, historical screenshots), `Wayback CDX` prefix scans (`osint_probe.py wayback-cdx example.org --match domain`).

## 4. Handling rule

Every habitat listed here is a **public-source lead generator**. Always verify
the underlying primary record, check date/era alignment, collapse copied
lineages, and respect [safety policy](safety-policy.md).
