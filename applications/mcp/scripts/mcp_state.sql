CREATE TABLE IF NOT EXISTS tbx_autotest_mcp_record (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    owner BIGINT NOT NULL,
    kind VARCHAR(40) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    record_key VARCHAR(255) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    revision BIGINT NOT NULL,
    expiry DOUBLE NULL,
    payload LONGTEXT NOT NULL,
    PRIMARY KEY (id),
    UNIQUE KEY owner_kind_key (owner, kind, record_key),
    KEY owner_kind_id (owner, kind, id),
    KEY expiry_index (expiry)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
