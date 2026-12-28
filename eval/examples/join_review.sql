-- MySQL 演示结构。可在构建预览中排除两条命名推断的 JOIN，再从知识库详情审核。
CREATE TABLE join_lab.customers (
    id BIGINT PRIMARY KEY,
    customer_name TEXT COMMENT '客户姓名'
) COMMENT '客户资料';

CREATE TABLE join_lab.products (
    id BIGINT PRIMARY KEY,
    product_name TEXT COMMENT '商品名称'
) COMMENT '商品目录';

CREATE TABLE join_lab.orders (
    order_id BIGINT PRIMARY KEY,
    customer_id BIGINT,
    product_id BIGINT,
    total DECIMAL(12,2) COMMENT '实付金额'
) COMMENT '订单明细';
