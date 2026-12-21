-- NYC yellow taxi trips (Kaggle: elemento/nyc-yellow-taxi-trip-data), loaded by run_benchmark.py --dataset taxi.
-- January and February 2016. Keys, foreign keys and indexes are added after the load (AFTER_LOAD).
DROP SCHEMA IF EXISTS taxi CASCADE;
CREATE SCHEMA taxi;

CREATE TABLE taxi.payment_types (
    id   smallint NOT NULL,
    name text NOT NULL
);

CREATE TABLE taxi.trips (
    vendor_id             smallint,
    tpep_pickup_datetime  timestamp,
    tpep_dropoff_datetime timestamp,
    passenger_count       smallint,
    trip_distance         numeric(10, 2),
    pickup_longitude      float8,
    pickup_latitude       float8,
    ratecode_id           smallint,
    store_and_fwd_flag    text,
    dropoff_longitude     float8,
    dropoff_latitude      float8,
    payment_type          smallint,
    fare_amount           numeric(10, 2),
    extra                 numeric(10, 2),
    mta_tax               numeric(10, 2),
    tip_amount            numeric(10, 2),
    tolls_amount          numeric(10, 2),
    improvement_surcharge numeric(10, 2),
    total_amount          numeric(10, 2)
);
