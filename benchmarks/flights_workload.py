"""Benchmark workload on the 2015 US flight delays (Kaggle: usdot/flight-delays): 5.8 million flights.

The other datasets mostly have independent columns. This one has strongly dependent ones, where the planner
multiplies selectivities that are not independent:

- a cancellation reason exists only for cancelled flights;
- departure and arrival delays move together;
- an airline flies mostly from its hubs (JetBlue at JFK);
- long distances and short air times exclude each other.

It also builds index kinds the duration model does not cover (BRIN, hash) and a partial index. The data is
real; the statements are ours.
"""

from __future__ import annotations

from workload import Ddl, Dml, Query

SCHEMA = "flights"
TITLE = "2015 ABD uçuş gecikmeleri (Kaggle) gerçek veri"
SCHEMA_FILE = "flights_schema.sql"

DML = [
    Dml("D1", "UPDATE flights.flights SET departure_delay = 0 WHERE origin_airport = 'JFK' AND airline = 'B6'",
        "bağımlı kolonlar: havayolu ve merkez havalimanı"),
    Dml("D2", "DELETE FROM flights.flights WHERE cancelled = 1 AND cancellation_reason = 'B'",
        "bağımlı kolonlar: iptal nedeni yalnızca iptallerde"),
    Dml("D3", "UPDATE flights.flights SET taxi_in = 0 WHERE arrival_delay > 120 AND departure_delay > 120",
        "bağımlı kolonlar: iki gecikme birlikte"),
    Dml("D4", "DELETE FROM flights.airlines WHERE iata_code = 'VX'", "tek satır + büyük cascade",
        cascade=("flights.flights",)),
    Dml("D5", "UPDATE flights.flights SET taxi_out = 0 WHERE distance > 2000 AND air_time < 200",
        "birbirini dışlayan koşullar"),
    Dml("D6", "UPDATE flights.flights SET taxi_out = taxi_out + 1 "
              "WHERE flight_date BETWEEN '2015-07-01' AND '2015-07-07'", "tarih aralığı, indeksli, fiziksel sırada"),
    Dml("D7", "DELETE FROM flights.flights WHERE diverted = 1", "nadir değer (MCV)"),
    Dml("D8", "UPDATE flights.flights SET taxi_out = taxi_out + 1 WHERE origin_airport = 'ATL'",
        "en sık değer, büyük UPDATE"),
    Dml("D9", "DELETE FROM flights.flights WHERE origin_airport IN "
              "(SELECT iata_code FROM flights.airports WHERE state = 'AK')", "IN (alt sorgu)"),
    Dml("D10", "UPDATE flights.flights SET taxi_in = 0 WHERE day_of_week = 7 AND month = 12",
        "bağımsız iki koşul (kontrol)"),
    Dml("D11", "UPDATE flights.flights SET tail_number = NULL WHERE tail_number = 'N480HA'",
        "eşitlik, indeksli kolon"),
    Dml("D12", "DELETE FROM flights.flights WHERE month = 10 AND origin_airport ~ '^[0-9]'",
        "bağımlı kolonlar: Ekim'de sayısal havalimanı kodu"),
]

DDL = [
    Ddl("M1", "CREATE INDEX flights_dest ON flights.flights (destination_airport)", "index_build",
        "flights.flights"),
    Ddl("M2", "CREATE INDEX flights_date_brin ON flights.flights USING brin (flight_date)", "index_build",
        "flights.flights"),
    Ddl("M3", "CREATE INDEX flights_tail_hash ON flights.flights USING hash (tail_number)", "index_build",
        "flights.flights"),
    Ddl("M4", "ALTER TABLE flights.flights ALTER COLUMN distance TYPE bigint", "rewrite", "flights.flights"),
    Ddl("M5", "ALTER TABLE flights.flights ADD CONSTRAINT distance_positive CHECK (distance > 0)", "scan",
        "flights.flights"),
    Ddl("M6", "ALTER TABLE flights.flights ALTER COLUMN origin_airport SET NOT NULL", "scan", "flights.flights"),
    Ddl("M7", "CREATE INDEX flights_airline_origin_delay ON flights.flights (airline, origin_airport, departure_delay)",
        "index_build", "flights.flights"),
    Ddl("M8", "ALTER TABLE flights.flights ADD COLUMN late boolean GENERATED ALWAYS AS (arrival_delay > 15) STORED",
        "rewrite", "flights.flights"),
    Ddl("M9", "CLUSTER flights.flights USING flights_origin", "rewrite", "flights.flights"),
    Ddl("M10", "CREATE INDEX flights_cancelled ON flights.flights (flight_date) WHERE cancelled = 1",
        "index_build", "flights.flights"),
    Ddl("M11", "ALTER TABLE flights.flights ADD CONSTRAINT flights_dest_fk FOREIGN KEY (destination_airport) "
               "REFERENCES flights.airports NOT VALID", "metadata", "flights.flights"),
    Ddl("M12", "ALTER TABLE flights.flights ALTER COLUMN cancellation_reason TYPE varchar", "metadata",
        "flights.flights"),
]

QUERIES = [
    Query("Q1", "SELECT airline, avg(arrival_delay) FROM flights.flights GROUP BY 1 ORDER BY 2 DESC"),
    Query("Q2", "SELECT a.state, count(*) FROM flights.flights f JOIN flights.airports a "
                "ON a.iata_code = f.origin_airport WHERE f.cancelled = 1 GROUP BY 1 ORDER BY 2 DESC LIMIT 10"),
    Query("Q3", "SELECT id FROM flights.flights WHERE cancelled = 1 AND cancellation_reason = 'B'"),
    Query("Q4", "SELECT id FROM flights.flights WHERE arrival_delay > 120 AND departure_delay > 120"),
    Query("P1", "SELECT * FROM flights.flights WHERE id = 1000"),
    Query("P2", "SELECT * FROM flights.flights WHERE airline = 'HA' AND flight_number = 1"),
]

FILES = [
    ("airlines", "airlines.csv"),
    ("airports", "airports.csv"),
    ("flights", "flights.csv"),
]

# A key and a date column (one rewrite), then the indexes. The foreign key to airlines cascades (D4); there
# is none to airports, because October's rows use numeric airport codes.
AFTER_LOAD = """
ALTER TABLE flights.airlines ADD PRIMARY KEY (iata_code);
ALTER TABLE flights.airports ADD PRIMARY KEY (iata_code);
ALTER TABLE flights.flights ADD COLUMN id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    ADD COLUMN flight_date date GENERATED ALWAYS AS (make_date(year, month, day)) STORED;
ALTER TABLE flights.flights ADD FOREIGN KEY (airline) REFERENCES flights.airlines ON DELETE CASCADE;
CREATE INDEX flights_airline_number ON flights.flights (airline, flight_number);
CREATE INDEX flights_origin ON flights.flights (origin_airport);
CREATE INDEX flights_date ON flights.flights (flight_date);
CREATE INDEX flights_tail ON flights.flights (tail_number);
"""
