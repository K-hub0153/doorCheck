CREATE TABLE `pos_aging_record` (
    `id` BIGINT NOT NULL AUTO_INCREMENT COMMENT '主键',
    `run_id` VARCHAR(32) NOT NULL COMMENT '单机老化任务编号',
    `record_seq` INT NOT NULL COMMENT '任务内记录序号',
    `record_kind` VARCHAR(32) NOT NULL COMMENT '采样或关键事件类型',
    `record_data` TEXT NOT NULL COMMENT '精简指标、原始异常值或复测结果',
    `gmt_create` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP COMMENT '创建时间',
    `gmt_update` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP on update CURRENT_TIMESTAMP COMMENT '更新时间',
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_run_seq` (`run_id`, `record_seq`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COMMENT='POS整机老化精简采样与复测事件';
