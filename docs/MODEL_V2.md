# Total Rasyo V2 — puanlama modeli

Bu belge geçerli modeli anlatır. Eski belgelerdeki ağırlık, eşik, veto ve
"iki eksenli M2" anlatımları tarihsel kayıttır; çelişirse bu belge geçerlidir.

## İlke

Her modül **tek bir kavramı** ölçer, aynı dağılıma (0–1 yüzdelik) getirilir ve
eksik veri puana çevrilmez.

| Modül | Ağırlık | Ne ölçer |
|---|---|---|
| M2 | 0,35 | Ucuzluk: sektör motoru; yoksa güncel fiyatla emsal çarpanlar |
| M1 | 0,30 | Kalite: sektör içi seviye (%75) + yıllık iyileşme (%25) |
| Ek4 | 0,15 | 12-1 momentum: son ay hariç 12 aylık getiri / oynaklık |
| M3 | 0,10 | Son 63 işlem günü alfası (piyasa ve sektörden arındırılmış) |
| Ek9 | 0,10 | Düşük oynaklık |
| Ek1 | 0,00 | İyi oran genişliği; M1 ile aynı bilgi olduğu için yalnız raporlanır |

- Karar: **≥ 0,62 AL**, **≥ 0,52 İZLE**, altı UZAK.
- Veto: **M1 < 0,25** ise skor × 0,60. Her sektörde aynı ölçüde çalışır.
- Altı modülden biri eksikse skor ve karar **boş** kalır.

**Ağırlıklar ve eşikler önseldir, gerçek BIST verisiyle doğrulanmadı.** Doğrulama
yolu aşağıdadır.

## Kalite (M1)

1. Oranlar son dört çeyreğin toplamıyla (TTM) hesaplanır; tek çeyreğin mevsimi
   sıralamayı değiştirmez.
2. Her dönem, o gün görünen raporlar arasında sektör içi yüzdelik alınır. Havuz
   dönemdir; `version_tag` havuzu bölmez. 5 şirketten küçük havuz puan üretmez.
3. Oran → sütun ortalaması → sütun ağırlığı. Bir sütunda çok oran olması onun
   ağırlığını büyütmez.
4. Eksik oran ortalamadan çıkar. Kapsam %50'nin altındaysa not verilmez.
5. Bileşik not sektör içinde yeniden sıralanır (`rsc_core_norm`).

Aynı şirket/dönem için tek sürüm seçilir (`visible_reports.py`): eksiksiz resmî
KAP > CSV > eksik KAP, sonra en yeni yayın. Resmî KAP verisi M1'e bu yolla ulaşır.

## Ucuzluk (M2)

M2'de "fiyat düştü" bileşeni yoktur; o bilgi momentumun tersidir ve modülleri
birbirine götürüyordu. Beklenen band, takip ve süreklilik **tanı** olarak
kalır. Band, rapor gününden bugüne XU100 getirisiyle taşınır: piyasayla birlikte
düşen hisse ucuzlamış sayılmaz.

Sektör motorlarının `v2` ayarlarında `follow_axis_weight` 0'dır. Kullanılamayan
değerleme 0,5 sayılmaz; kaynak yok kabul edilir.

## Enflasyon

`core.cpi_index` çeyrek sonu TÜFE endeksini tutar. Yüklüyse TTM toplamları,
ortalamalar ve yıllık büyüme hedef dönemin satın alma gücünde hesaplanır; yüklü
ama gereken çeyrek eksikse oran üretilmez. Hiç yüklü değilse CSV oranları nominaldir.

KAP kümülatif rakamlarında TMS 29 uygulayan aileler (`inflation_accounting`)
için önceki kümülatif tutar önce dönem sonu gücüne taşınır:

```text
çeyrek = 9A − 6A × TÜFE(Eylül) / TÜFE(Haziran)
```

Bu aileler için TÜFE yüklü değilse çeyrek **üretilmez** (`CPI_MISSING`).
2023 yıl sonu ile Eylül 2023 farklı esasta olduğu için o çeyrek de boş kalır.

```bash
python -m src.app.cli ingest-cpi --file data/cpi_index.csv
```

Dosya biçimi: `data_templates/cpi_index.csv` (`period_end,cpi_index`; değerler TÜİK).

## Backtest

- Sinyal kapanışta üretilir, **ertesi işlem günü** kapanışında uygulanır.
- `hold > step` ise sermaye eşit kollara bölünür; aynı para iki pencerede birden
  bileşiklenmez. Oynaklık ve bilgi oranı kol döngüsüne göre yıllıklandırılır.
- Fiyatı tamamlanmayan pencere kullanılmaz.
- `--cost-bps` tek yön işlem maliyeti, `--risk-free` Sharpe için yıllık faizdir.

## Ağırlıkları doğrulamak

```bash
python -m src.app.cli optimize-weights --start 2021-01-01 --end 2026-01-01 \
  --hold 20 --holdout 0.30
```

Ağırlık ilk %70'te seçilir, araya elde tutma süresi kadar boşluk konur, son %30'da
mevcut ağırlıklarla karşılaştırılır. `holdout.accept` yalnız fark t > 2 ise
`true` olur; `false` iken `config/weights.json` değiştirilmemelidir. Aynı sınama
dönemi tekrar tekrar kullanılırsa bu koruma geçersizleşir.

## Geçiş

1. `psql -f sql/043_cpi_index.sql`, ardından `ingest-cpi`.
2. KAP hattı: `materialize-company-facts` (türetme sürümü 2) ve
   `calc-company-ratios --with-val --derivation-config ...`.
3. CSV hattı: `calc-ratios`. Oran tanımları değiştiği için bu adım zorunludur.
4. `run-daily`. Eski `module_scores` satırları V1 modeline aittir; V2 ile
   karşılaştırılmamalı, geçmiş tarihler yeniden üretilmelidir.

## Bilinen sınırlar

- Ticari borç alanı yoktur; borç devir süresi kapalı, nakit döngüsü DSO + DIO'dur.
- Geçmiş çarpanlarda düzeltilmiş fiyat, dönemin pay sayısıyla çarpılır; bedelsiz
  sonrası eski çarpanlar düşük görünebilir. Pay sayısı geçmişi gerektirir.
- Tarihsel evren `is_active` alanından gelir; `backtest` komutu borsadan çıkan
  şirketleri görmez (hayatta kalma yanlılığı).
- BANK için M1, `core.financials_quarterly` verisi gerektirir; KAP banka hattı
  yalnız M2 üretir.
