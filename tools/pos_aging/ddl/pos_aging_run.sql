CREATE TABLE `pos_aging_run` (
    `id` BIGINT NOT NULL AUTO_INCREMENT COMMENT '主键',
    `run_id` VARCHAR(32) NOT NULL COMMENT '单机老化任务编号',
    `batch_id` VARCHAR(32) NOT NULL COMMENT '工位批次编号',
    `device_sn` VARCHAR(128) NOT NULL COMMENT '设备自动读取的机身序列号',
    `device_id` VARCHAR(64) NOT NULL COMMENT '设备老化应用安装标识',
    `device_ip` VARCHAR(45) NOT NULL COMMENT '设备无线局域网地址',
    `run_result` VARCHAR(16) NOT NULL COMMENT '任务最终结论',
    `ended_at` DATETIME NOT NULL COMMENT '任务结束时间，UTC',
    `summary_data` TEXT NOT NULL COMMENT '单机老化报告摘要',
    `gmt_create` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `gmt_update` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP on update CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_run_id` (`run_id`),
    KEY `idx_batch_id` (`batch_id`),
    KEY `idx_device_sn` (`device_sn`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='POS整机老化单机任务与报告摘要';
