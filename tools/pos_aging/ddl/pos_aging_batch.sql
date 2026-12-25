CREATE TABLE `pos_aging_batch` (
    `id` BIGINT NOT NULL AUTO_INCREMENT COMMENT '主键',
    `batch_id` VARCHAR(32) NOT NULL COMMENT '工位批次编号',
    `owner_account` VARCHAR(64) NOT NULL COMMENT '本地老化账号',
    `started_at` DATETIME NOT NULL COMMENT '批次开始时间，UTC',
    `plan_data` TEXT NOT NULL COMMENT '批次加压及保护计划快照',
    `archive_hash` VARCHAR(64) NOT NULL COMMENT '本地归档包的 SHA256 摘要',
    `gmt_create` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `gmt_update` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP on update CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_batch_id` (`batch_id`),
    KEY `idx_owner_start` (`owner_account`, `started_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='POS整机老化批次与同步凭据';
