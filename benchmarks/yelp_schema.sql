-- Yelp Open Dataset (Kaggle: yelp-dataset/yelp-dataset), loaded by run_benchmark.py --dataset yelp.
-- The JSON files are converted to CSV first (see yelp_workload.py); users.friends is replaced by its count.
-- Keys, foreign keys and indexes are added after the load (AFTER_LOAD).
DROP SCHEMA IF EXISTS yelp CASCADE;
CREATE SCHEMA yelp;

CREATE TABLE yelp.business (
    business_id  text NOT NULL,
    name         text,
    address      text,
    city         text,
    state        text,
    postal_code  text,
    latitude     float8,
    longitude    float8,
    stars        real,
    review_count int,
    is_open      int,
    attributes   jsonb,
    categories   text,
    hours        jsonb
);

CREATE TABLE yelp.review (
    review_id   text NOT NULL,
    user_id     text NOT NULL,
    business_id text NOT NULL,
    stars       real,
    useful      int,
    funny       int,
    cool        int,
    text        text,
    date        timestamp
);

CREATE TABLE yelp.users (
    user_id            text NOT NULL,
    name               text,
    review_count       int,
    yelping_since      timestamp,
    useful             int,
    funny              int,
    cool               int,
    elite              text,
    friend_count       int,
    fans               int,
    average_stars      real,
    compliment_hot     int,
    compliment_more    int,
    compliment_profile int,
    compliment_cute    int,
    compliment_list    int,
    compliment_note    int,
    compliment_plain   int,
    compliment_cool    int,
    compliment_funny   int,
    compliment_writer  int,
    compliment_photos  int
);

CREATE TABLE yelp.tip (
    user_id          text NOT NULL,
    business_id      text NOT NULL,
    text             text,
    date             timestamp,
    compliment_count int
);

CREATE TABLE yelp.checkin (
    business_id text NOT NULL,
    date        text
);
