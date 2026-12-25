CREATE TABLE `pos_aging_item_run` (
    `id` BIGINT NOT NULL AUTO_INCREMENT COMMENT '主键',
    `run_id` VARCHAR(32) NOT NULL COMMENT '单机老化任务编号',
    `item_code` VARCHAR(16) NOT NULL COMMENT '老化检测项编码',
    `item_result` VARCHAR(16) NOT NULL COMMENT '单项老化结论',
    `item_data` TEXT NOT NULL COMMENT '单项实测值和加压参数',
    `gmt_create` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `gmt_update` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP on update CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_run_item` (`run_id`, `item_code`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='POS整机老化各检测项结论与指标';
