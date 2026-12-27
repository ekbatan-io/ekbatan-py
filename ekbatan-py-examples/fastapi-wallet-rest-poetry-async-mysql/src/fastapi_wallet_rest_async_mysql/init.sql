-- Runs once, as root, when the server's data directory is first made: after the image has made
-- the service's own login, `wallet`, and given it its own database. The first migration makes the
-- event tables' database, wallet_eventlog, and writes tables into it, so the login gets that
-- database too, and nothing more. compose.yaml and the tests hand this file to the server.
GRANT ALL PRIVILEGES ON wallet_eventlog.* TO 'wallet'@'%';
FLUSH PRIVILEGES;
