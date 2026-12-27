-- MariaDB has no schemas inside a database: a schema *is* a database. So the framework's two
-- event tables go in a database of their own beside this one, on a server every database there
-- shares. It is named after the service, `wallet_eventlog`, the name ekbatan.yaml gives
-- (eventlogSchema), so another service on the same server keeps its events apart. Created from
-- this database's connection, so its login needs the right to create this one database and to use
-- it: init.sql gives the service's login, `wallet`, exactly that.
CREATE DATABASE IF NOT EXISTS wallet_eventlog;
