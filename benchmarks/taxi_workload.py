"""Benchmark workload on NYC yellow taxi trips (Kaggle: elemento/nyc-yellow-taxi-trip-data): January and
February 2016, 22 million trips.

What the other datasets do not have:

- money columns that follow each other: a JFK trip (rate code 2) has a flat $52 fare, long trips cost more;
- two timestamps a few minutes apart (pickup and drop-off), so ranges on both are strongly dependent;
- rows with no GPS fix, where longitude and latitude are both 0;
- a day the histogram cannot see: the 23 January 2016 blizzard, when almost no taxi drove;
- rows stored in time order, where a BRIN index fits.

The data is real; the statements are ours.
"""

from __future__ import annotations

from workload import Ddl, Dml, Query

SCHEMA = "taxi"
TITLE = "NYC sarı taksi yolculukları 2016 (Kaggle) gerçek veri"
SCHEMA_FILE = "taxi_schema.sql"

DML = [
    Dml("D1", "UPDATE taxi.trips SET extra = 0 WHERE ratecode_id = 2 AND fare_amount = 52",
        "bağımlı eşitlikler: JFK sabit ücreti"),
    Dml("D2", "DELETE FROM taxi.trips WHERE trip_distance > 20 AND fare_amount > 60",
        "bağımlı aralıklar: uzun yol ve yüksek ücret"),
    Dml("D3", "UPDATE taxi.trips SET tolls_amount = 0 WHERE payment_type = 1 AND tip_amount > 20",
        "bağımlı koşullar: bahşiş yalnızca kartla kaydedilir"),
    Dml("D4", "DELETE FROM taxi.payment_types WHERE id = 3", "tek satır + büyük cascade",
        cascade=("taxi.trips",)),
    Dml("D5", "UPDATE taxi.trips SET extra = extra + 0 "
              "WHERE tpep_pickup_datetime >= '2016-01-23' AND tpep_pickup_datetime < '2016-01-24'",
        "histogramın göremediği gün (kar fırtınası)"),
    Dml("D6", "UPDATE taxi.trips SET extra = extra + 0 "
              "WHERE tpep_pickup_datetime >= '2016-02-01 08:00' AND tpep_pickup_datetime < '2016-02-01 09:00' "
              "AND tpep_dropoff_datetime < '2016-02-01 09:00'", "bağımlı aralıklar: iki zaman damgası"),
    Dml("D7", "DELETE FROM taxi.trips WHERE passenger_count = 0", "nadir değer"),
    Dml("D8", "DELETE FROM taxi.trips WHERE tpep_dropoff_datetime < tpep_pickup_datetime",
        "iki kolonun karşılaştırılması"),
    Dml("D9", "UPDATE taxi.trips SET store_and_fwd_flag = 'N' WHERE store_and_fwd_flag = 'Y'", "nadir değer (MCV)"),
    Dml("D10", "UPDATE taxi.trips SET extra = extra + 0 WHERE vendor_id = 1 AND passenger_count = 6",
        "iki koşul (kontrol)"),
    Dml("D11", "DELETE FROM taxi.trips WHERE pickup_longitude = 0 AND pickup_latitude = 0",
        "bağımlı eşitlikler: GPS yok"),
    Dml("D12", "UPDATE taxi.trips SET extra = extra + 0 WHERE payment_type IN "
               "(SELECT id FROM taxi.payment_types WHERE name = 'Dispute')", "IN (alt sorgu), tek koşul"),
]

DDL = [
    Ddl("M1", "CREATE INDEX trips_dropoff ON taxi.trips (tpep_dropoff_datetime)", "index_build", "taxi.trips"),
    Ddl("M2", "CREATE INDEX trips_pickup_brin ON taxi.trips USING brin (tpep_pickup_datetime)", "index_build",
        "taxi.trips"),
    Ddl("M3", "CREATE INDEX trips_fare_total ON taxi.trips (fare_amount, total_amount)", "index_build",
        "taxi.trips"),
    Ddl("M4", "ALTER TABLE taxi.trips ALTER COLUMN passenger_count TYPE int", "rewrite", "taxi.trips"),
    Ddl("M5", "ALTER TABLE taxi.trips ADD CONSTRAINT fare_sane CHECK (fare_amount > -1000)", "scan", "taxi.trips"),
    Ddl("M6", "ALTER TABLE taxi.trips ALTER COLUMN tpep_pickup_datetime SET NOT NULL", "scan", "taxi.trips"),
    Ddl("M7", "ALTER TABLE taxi.trips ADD COLUMN duration interval "
              "GENERATED ALWAYS AS (tpep_dropoff_datetime - tpep_pickup_datetime) STORED", "rewrite", "taxi.trips"),
    Ddl("M8", "CREATE INDEX trips_no_charge ON taxi.trips (tpep_pickup_datetime) WHERE payment_type = 3",
        "index_build", "taxi.trips"),
    # A hash index on ratecode_id (97% one value) had done 9% after 2.5 hours and was cancelled: each insert walks
    # the bucket's overflow chain (RESULTS.md). This one has few rows per value.
    Ddl("M9", "CREATE INDEX trips_pickup_hash ON taxi.trips USING hash (tpep_pickup_datetime)", "index_build",
        "taxi.trips"),
    Ddl("M10", "CREATE INDEX trips_pickup_hour ON taxi.trips (date_trunc('hour', tpep_pickup_datetime))",
        "index_build", "taxi.trips"),
    Ddl("M11", "ALTER TABLE taxi.trips ADD COLUMN note text", "metadata", "taxi.trips"),
    Ddl("M12", "ALTER TABLE taxi.trips ALTER COLUMN store_and_fwd_flag TYPE varchar", "metadata", "taxi.trips"),
]

QUERIES = [
    Query("Q1", "SELECT payment_type, avg(tip_amount) FROM taxi.trips GROUP BY 1 ORDER BY 1"),
    Query("Q2", "SELECT id FROM taxi.trips WHERE ratecode_id = 2 AND fare_amount = 52"),
    Query("Q3", "SELECT id FROM taxi.trips WHERE trip_distance > 20 AND fare_amount > 60"),
    Query("Q4", "SELECT id FROM taxi.trips WHERE pickup_longitude = 0 AND pickup_latitude = 0"),
    Query("P1", "SELECT * FROM taxi.trips WHERE id = 1000"),
    Query("P2", "SELECT * FROM taxi.trips "
                "WHERE tpep_pickup_datetime BETWEEN '2016-01-15 12:00' AND '2016-01-15 12:01'"),
]

FILES = [
    ("trips", "yellow_tripdata_2016-01.csv"),
    ("trips", "yellow_tripdata_2016-02.csv"),
]

# The payment type codes are from the TLC data dictionary; trips cascade from them (D4).
AFTER_LOAD = """
INSERT INTO taxi.payment_types VALUES (1, 'Credit card'), (2, 'Cash'), (3, 'No charge'), (4, 'Dispute'),
    (5, 'Unknown'), (6, 'Voided trip');
ALTER TABLE taxi.payment_types ADD PRIMARY KEY (id);
ALTER TABLE taxi.trips ADD COLUMN id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY;
ALTER TABLE taxi.trips ADD FOREIGN KEY (payment_type) REFERENCES taxi.payment_types ON DELETE CASCADE;
CREATE INDEX trips_pickup ON taxi.trips (tpep_pickup_datetime);
CREATE INDEX trips_payment ON taxi.trips (payment_type);
"""
