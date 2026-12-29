-- 升级时在平台 MySQL 库的同一会话中执行，可重复执行。迁移旧授权请在新版路由同步前运行。
-- 仅登记受路由权限保护的 POST。身份查询、网关上传页和协议根路径不入 tbx_router。
-- 不删除旧路径，不写令牌。发布前仍需原有项目、环境、用例等权限和相应数据范围。
SET NAMES utf8mb4;
DROP TEMPORARY TABLE IF EXISTS tmp_zsj_mcp_routes;
CREATE TEMPORARY TABLE tmp_zsj_mcp_routes AS
SELECT method, path, summary, tags, description FROM tbx_router WHERE 1 = 0;
INSERT INTO tmp_zsj_mcp_routes (method, path, summary, tags, description) VALUES
('POST', '/zsj/autotest/mcp/case/import_jmeter_preview', '导入JMeter脚本预览', '自动化测试:用例', '上传一个JMX测试计划并按线程组生成用户脚本草稿。确认转换提示后，将选中草稿的case和steps提交至POST /yk/autotest/step/update_or_create_tree保存。'),
('POST', '/zsj/autotest/mcp/capture/create', '新增脚本响应样例', '自动化测试:用例', '将选中响应保存为当前账号可引用的短期样例。  :param body: 页面选择的响应 :param request: 已认证请求 :param services: 自动化资源服务 :param scope: 资源数据范围 :return: 样例引用和时效'),
('POST', '/zsj/autotest/mcp/publication/create', '新增脚本编排发布', '自动化测试:用例', '发布当前用户确认的脚本草稿。  :param data: 确认请求 :param request: 已认证的平台请求 :param services: 资源服务 :param scope: 用例权限范围 :return: 发布回执或已定位的失败'),
('POST', '/zsj/autotest/mcp/runtime/run_validate', '查询已保存脚本执行预览', '自动化测试:步骤', '查询已登记HTTP用例的精确目标。  :param body: 用例和选定配置 :param user: 当前用户 :return: 用例定义摘要'),
('POST', '/zsj/autotest/mcp/runtime/execute', '执行已授权脚本快照', '自动化测试:步骤', '复核并执行单次用例的授权快照。  :param body: 确认的运行意图 :param user: 当前用户 :return: 真实报告回执'),
('POST', '/zsj/autotest/mcp/runtime/task_created', '查询受托任务创建回执', '任务管理:任务', '核对创建计划与原生任务的持久关联。  :param body: 已提交的任务计划 :param user: 计划的发起人 :return: 已创建的任务或空记录'),
('POST', '/zsj/autotest/mcp/runtime/task_create', '新增受托执行任务', '任务管理:任务', '在原生任务事务内检查快照并保存受托执行标记。  :param body: 创建任务与已确认的目标摘要 :param user: 当前创建人 :return: 已禁用的任务记录与配置摘要'),
('POST', '/zsj/autotest/mcp/runtime/chain_validate', '查询串联脚本执行预览', '任务管理:任务', '解析串联脚本和目标场景。  :param body: 串联标识和输入 :param user: 当前授权主体 :return: 解析后的执行意图'),
('POST', '/zsj/autotest/mcp/runtime/chain_execute', '执行已授权串联脚本', '任务管理:任务', '冻结本次串联定义后逐节点运行。  :param body: 已确认的执行意图 :param user: 当前授权主体 :return: 所有节点及报告的批次回执'),
('POST', '/zsj/autotest/mcp/runtime/task_validate', '查询原生任务执行预览', '任务管理:任务', '校验当前用户运行整组任务的权限与目标。  :param body: 待运行任务 :param user: 当前用户 :return: 已解析的任务定义摘要'),
('POST', '/zsj/autotest/mcp/runtime/task_execute', '执行已授权原生任务', '任务管理:任务', '投递携带可追踪批次与受托主体的原生任务。  :param request: 携带受托凭证的原生请求 :param body: 任务与预期定义摘要 :param user: 当前用户 :return: 可恢复的Celery派发回执'),
('POST', '/zsj/autotest/mcp/runtime/task_start', '启动已授权任务调度', '任务管理:任务', '绑定可复核的调度主体并启用原生调度。  :param request: 携带受托凭证的原生请求 :param body: 任务与预期配置摘要 :param user: 当前用户 :return: 启用结果与最近触发时间'),
('POST', '/zsj/autotest/mcp/runtime/task_stop', '停止已授权任务调度', '任务管理:任务', '复核配置并停止后续调度。  :param body: 待停用任务与配置摘要 :param user: 当前用户 :return: 停用回执');

START TRANSACTION;
INSERT INTO tbx_router (method, path, summary, tags, description, available_only_admin, created_time, updated_time)
SELECT src.method, src.path, src.summary, src.tags, src.description, 0, NOW(6), NOW(6)
FROM tmp_zsj_mcp_routes src
LEFT JOIN tbx_router r ON r.method = src.method AND r.path = src.path
WHERE r.id IS NULL;

-- 保留自定义角色原有 MCP 路由授权，迁移期间旧记录还在时生效。
INSERT INTO tbx_role_routers (tbx_role_id, router_id)
SELECT DISTINCT old_link.tbx_role_id, r.id
FROM (
    SELECT method, path, REPLACE(REPLACE(path, '/mcp/runtime/', '/mcp_runtime/'),
                                 '/mcp/case/', '/case/') AS previous_path
    FROM tmp_zsj_mcp_routes
) src
JOIN tbx_router r ON r.method = src.method AND r.path = src.path
JOIN tbx_router old_route ON old_route.method = src.method
    AND old_route.path IN (src.previous_path, CONCAT('/yk', SUBSTRING(src.previous_path, 5)))
    AND old_route.id <> r.id
JOIN tbx_role_routers old_link ON old_link.router_id = old_route.id
LEFT JOIN tbx_role_routers present ON present.router_id = r.id AND present.tbx_role_id = old_link.tbx_role_id
WHERE present.router_id IS NULL AND r.available_only_admin = 0;

-- 普通用户按内置业务权限规则绑定。白名单默认使用同一角色。
-- 仅有自定义角色的白名单账号另用仅本人范围的专用角色，只补建稿与导入，不额外授予执行权限。
INSERT INTO tbx_role (code, name, description, select_scope, update_scope, delete_scope, created_time, updated_time)
SELECT 'McpDraftZsj', 'MCP建稿与导入', '仅补充白名单建稿接口', 'SELF', 'SELF', 'SELF', NOW(6), NOW(6)
WHERE NOT EXISTS (SELECT 1 FROM tbx_role WHERE code = 'McpDraftZsj')
AND EXISTS (
    SELECT 1 FROM tbx_accept_user a
    WHERE NOT EXISTS (SELECT 1 FROM tbx_user_role ur JOIN tbx_role t ON t.id = ur.role_id
                      WHERE ur.tbx_user_id = a.user_id AND t.code = 'Users')
);

INSERT INTO tbx_role_routers (tbx_role_id, router_id)
SELECT t.id, r.id
FROM tbx_role t
CROSS JOIN tmp_zsj_mcp_routes src
JOIN tbx_router r ON r.method = src.method AND r.path = src.path
LEFT JOIN tbx_role_routers rr ON rr.tbx_role_id = t.id AND rr.router_id = r.id
WHERE rr.router_id IS NULL AND r.available_only_admin = 0
AND (t.code = 'Users' OR (t.code = 'McpDraftZsj' AND t.description = '仅补充白名单建稿接口'
     AND src.path NOT LIKE '/zsj/autotest/mcp/runtime/%'));

INSERT INTO tbx_user_role (tbx_user_id, role_id)
SELECT a.user_id, t.id
FROM tbx_accept_user a
JOIN tbx_user u ON u.id = a.user_id AND u.user_type = 9
JOIN tbx_role t ON t.code = 'McpDraftZsj' AND t.description = '仅补充白名单建稿接口'
    AND t.select_scope = 'SELF' AND t.update_scope = 'SELF' AND t.delete_scope = 'SELF'
WHERE NOT EXISTS (SELECT 1 FROM tbx_user_role ur JOIN tbx_role b ON b.id = ur.role_id
                  WHERE ur.tbx_user_id = a.user_id AND b.code IN ('Users', 'McpDraftZsj'))
AND NOT EXISTS (SELECT 1 FROM tbx_role_routers rr JOIN tbx_router r ON r.id = rr.router_id
                WHERE rr.tbx_role_id = t.id AND (r.method <> 'POST' OR r.path NOT IN (
                '/zsj/autotest/case/import_jmeter_preview', '/zsj/autotest/mcp/case/import_jmeter_preview', '/zsj/autotest/mcp/capture/create',
                '/zsj/autotest/mcp/publication/create')));
COMMIT;

-- 核对 Users 应有 13 条。第二个结果应为空，列出建稿接口未齐的白名单账号 ID，不查询令牌。
SELECT COUNT(*) AS users_mcp_routes FROM tmp_zsj_mcp_routes src
JOIN tbx_router r ON r.path = src.path AND r.method = src.method AND r.available_only_admin = 0
JOIN tbx_role_routers rr ON rr.router_id = r.id JOIN tbx_role t ON t.id = rr.tbx_role_id AND t.code = 'Users';

SELECT a.user_id, COUNT(DISTINCT src.path) AS granted_draft_routes
FROM tbx_accept_user a
LEFT JOIN tbx_user_role ur ON ur.tbx_user_id = a.user_id
LEFT JOIN tbx_role_routers rr ON rr.tbx_role_id = ur.role_id
LEFT JOIN tbx_router r ON r.id = rr.router_id AND r.available_only_admin = 0
LEFT JOIN tmp_zsj_mcp_routes src ON src.path = r.path AND src.method = r.method
    AND src.path NOT LIKE '/zsj/autotest/mcp/runtime/%'
GROUP BY a.user_id HAVING COUNT(DISTINCT src.path) <> 3;
DROP TEMPORARY TABLE tmp_zsj_mcp_routes;
