-- 2015 Flight Delays and Cancellations (Kaggle: usdot/flight-delays) için şema.
-- Kolonlar CSV dosyalarındaki sırayı izler; veri bu depoda yoktur, kullanıcı indirir.
-- Bu veri seti birbirine bağlı kolonları dener: kalkış ve varış gecikmesi, iptal ve iptal nedeni,
-- havayolu ve merkez havalimanı. Ekim 2015 satırlarında havalimanları sayısal kodla yazılıdır (verinin
-- kendisinden); bu yüzden havalimanına yabancı anahtar yoktur. Anahtar, tarih kolonu ve indeksler
-- yüklemeden sonra eklenir (flights_workload.AFTER_LOAD).
CREATE SCHEMA flights;
SET search_path = flights;

CREATE TABLE airlines (iata_code text NOT NULL, airline text);
CREATE TABLE airports (iata_code text NOT NULL, airport text, city text, state text, country text,
                       latitude float8, longitude float8);
CREATE TABLE flights (
    year int, month int, day int, day_of_week int, airline text NOT NULL, flight_number int, tail_number text,
    origin_airport text, destination_airport text, scheduled_departure int, departure_time int,
    departure_delay int, taxi_out int, wheels_off int, scheduled_time int, elapsed_time int, air_time int,
    distance int, wheels_on int, taxi_in int, scheduled_arrival int, arrival_time int, arrival_delay int,
    diverted int, cancelled int, cancellation_reason text, air_system_delay int, security_delay int,
    airline_delay int, late_aircraft_delay int, weather_delay int);
