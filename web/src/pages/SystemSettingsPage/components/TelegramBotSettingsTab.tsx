import { useCallback, useEffect, useState } from 'react';
import {
  Alert,
  Button,
  Collapse,
  Descriptions,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Skeleton,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd';
import type { ColumnsType } from 'antd/es/table';
import {
  ApiOutlined,
  FolderOpenOutlined,
  KeyOutlined,
  ReloadOutlined,
  SaveOutlined,
  SyncOutlined,
} from '@ant-design/icons';
import { useI18n } from '../../../i18n';
import PathSelectorModal from '../../../components/PathSelectorModal';
import SettingsSection from './SettingsSection';
import {
  getTelegramBotConfig,
  getTelegramBotStatus,
  restartTelegramBot,
  sendTelegramUserCode,
  testTelegramBot,
  updateTelegramBotConfig,
  verifyTelegramUserCode,
  type TelegramBotConfig,
  type TelegramBotStatus,
  type TelegramConflictStrategy,
  type TelegramProxyProtocol,
  type TelegramTransferRecord,
} from '../../../api/telegramBot';

interface TelegramBotSettingsTabProps {
  isActive?: boolean;
}

interface TelegramBotFormValues {
  enabled: boolean;
  bot_token: string;
  api_id: string;
  api_hash: string;
  user_session_string: string;
  target_dir: string;
  allowed_users: string;
  allowed_chats: string;
  auto_delete: boolean;
  auto_create_dir: boolean;
  conflict_strategy: TelegramConflictStrategy;
  max_concurrency: number;
  proxy_protocol: TelegramProxyProtocol;
  proxy_host: string;
  proxy_port: number | null;
  proxy_username: string;
  proxy_password: string;
}

const DEFAULT_CONFIG: TelegramBotConfig = {
  enabled: false,
  bot_token: '',
  api_id: null,
  api_hash: '',
  user_session_string: '',
  target_dir: '/',
  allowed_users: [],
  allowed_chats: [],
  auto_delete: false,
  auto_create_dir: true,
  conflict_strategy: 'rename',
  max_concurrency: 3,
  proxy_protocol: '',
  proxy_host: '',
  proxy_port: null,
  proxy_username: '',
  proxy_password: '',
};

function configToFormValues(cfg: TelegramBotConfig): TelegramBotFormValues {
  return {
    enabled: cfg.enabled,
    bot_token: cfg.bot_token || '',
    api_id: cfg.api_id ? String(cfg.api_id) : '',
    api_hash: cfg.api_hash || '',
    user_session_string: cfg.user_session_string || '',
    target_dir: cfg.target_dir || '/',
    allowed_users: (cfg.allowed_users || []).join(', '),
    allowed_chats: (cfg.allowed_chats || []).join(', '),
    auto_delete: Boolean(cfg.auto_delete),
    auto_create_dir: cfg.auto_create_dir !== false,
    conflict_strategy: cfg.conflict_strategy || 'rename',
    max_concurrency: Number(cfg.max_concurrency || 3),
    proxy_protocol: cfg.proxy_protocol || '',
    proxy_host: cfg.proxy_host || '',
    proxy_port: cfg.proxy_port ?? null,
    proxy_username: cfg.proxy_username || '',
    proxy_password: cfg.proxy_password || '',
  };
}

function splitList(raw?: string): string[] {
  if (!raw) return [];
  return raw
    .replace(/\n/g, ',')
    .split(',')
    .map((item) => item.trim().replace(/^@/, ''))
    .filter(Boolean);
}

function normalizePath(path?: string): string {
  const trimmed = (path || '/').trim();
  if (!trimmed) return '/';
  const segments = trimmed.split('/').filter(Boolean);
  return '/' + segments.join('/');
}

function formValuesToConfig(values: TelegramBotFormValues, enabledOverride?: boolean): TelegramBotConfig {
  const rawApiId = (values.api_id ?? '').trim();
  const parsedApiId = rawApiId ? Number(rawApiId) : null;
  if (rawApiId && (!Number.isInteger(parsedApiId) || (parsedApiId ?? 0) <= 0)) {
    throw new Error('API ID must be a positive integer');
  }
  const targetDir = normalizePath(values.target_dir);
  if (
    values.target_dir?.includes('\\')
    || values.target_dir?.split('/').some((seg) => seg === '.' || seg === '..')
  ) {
    throw new Error('Invalid target directory path');
  }
  return {
    enabled: enabledOverride !== undefined ? enabledOverride : Boolean(values.enabled),
    bot_token: (values.bot_token || '').trim(),
    api_id: parsedApiId,
    api_hash: (values.api_hash || '').trim(),
    user_session_string: (values.user_session_string || '').trim(),
    target_dir: targetDir,
    allowed_users: splitList(values.allowed_users),
    allowed_chats: splitList(values.allowed_chats),
    auto_delete: Boolean(values.auto_delete),
    auto_create_dir: Boolean(values.auto_create_dir),
    conflict_strategy: values.conflict_strategy || 'rename',
    max_concurrency: Math.max(1, Math.min(10, Number(values.max_concurrency || 3))),
    proxy_protocol: values.proxy_protocol || '',
    proxy_host: (values.proxy_host || '').trim(),
    proxy_port: values.proxy_port ? Number(values.proxy_port) : null,
    proxy_username: (values.proxy_username || '').trim(),
    proxy_password: values.proxy_password || '',
  };
}

function formatBytes(bytes?: number | null): string {
  if (bytes === undefined || bytes === null) return '-';
  let value = Math.max(0, bytes);
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let idx = 0;
  while (value >= 1024 && idx < units.length - 1) {
    value /= 1024;
    idx += 1;
  }
  return idx === 0 ? `${Math.round(value)} B` : `${value.toFixed(2)} ${units[idx]}`;
}

export default function TelegramBotSettingsTab({ isActive }: TelegramBotSettingsTabProps) {
  const { t } = useI18n();
  const [form] = Form.useForm<TelegramBotFormValues>();
  const [initialLoading, setInitialLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [toggling, setToggling] = useState(false);
  const [testing, setTesting] = useState(false);
  const [restarting, setRestarting] = useState(false);
  const [statusLoading, setStatusLoading] = useState(false);
  const [status, setStatus] = useState<TelegramBotStatus | null>(null);
  const [pathModalOpen, setPathModalOpen] = useState(false);

  // User session generator modal state
  const [sessionModalOpen, setSessionModalOpen] = useState(false);
  const [sessionStep, setSessionStep] = useState<'phone' | 'code'>('phone');
  const [sessionPhone, setSessionPhone] = useState('');
  const [sessionLoginId, setSessionLoginId] = useState('');
  const [sessionCode, setSessionCode] = useState('');
  const [sessionPassword, setSessionPassword] = useState('');
  const [sessionBusy, setSessionBusy] = useState(false);

  const watchEnabled = Form.useWatch('enabled', form);
  const watchAllowedUsers = Form.useWatch('allowed_users', form);
  const watchProxyProtocol = Form.useWatch('proxy_protocol', form);

  const loadAll = useCallback(async () => {
    setInitialLoading(true);
    try {
      const [cfg, st] = await Promise.all([getTelegramBotConfig(), getTelegramBotStatus()]);
      form.setFieldsValue(configToFormValues({ ...DEFAULT_CONFIG, ...cfg }));
      setStatus(st);
    } catch (err: any) {
      message.error(err?.message || t('Load failed'));
    } finally {
      setInitialLoading(false);
    }
  }, [form, t]);

  const refreshStatus = useCallback(async (quiet = false) => {
    if (!quiet) setStatusLoading(true);
    try {
      const st = await getTelegramBotStatus();
      setStatus(st);
    } catch (err: any) {
      if (!quiet) message.error(err?.message || t('Load failed'));
    } finally {
      if (!quiet) setStatusLoading(false);
    }
  }, [t]);

  useEffect(() => {
    loadAll();
  }, [loadAll]);

  useEffect(() => {
    if (!isActive) return;
    refreshStatus(true);
    const timer = window.setInterval(() => {
      refreshStatus(true);
    }, 5000);
    return () => window.clearInterval(timer);
  }, [isActive, refreshStatus]);

  const handleSave = async (values: TelegramBotFormValues) => {
    setSaving(true);
    try {
      const payload = formValuesToConfig(values);
      if (payload.enabled && !payload.bot_token) {
        message.error(t('Please input Telegram Bot Token'));
        return;
      }
      const nextStatus = await updateTelegramBotConfig(payload);
      setStatus(nextStatus);
      form.setFieldsValue(configToFormValues(payload));
      message.success(t('Saved successfully'));
    } catch (err: any) {
      message.error(err?.message || t('Save failed'));
    } finally {
      setSaving(false);
    }
  };

  const handleToggleEnabled = async (checked: boolean) => {
    setToggling(true);
    try {
      const currentValues = form.getFieldsValue(true) as TelegramBotFormValues;
      const payload = formValuesToConfig(currentValues, checked);
      if (checked && !payload.bot_token) {
        message.warning(t('Please input Telegram Bot Token before enabling'));
        return;
      }
      const nextStatus = await updateTelegramBotConfig(payload);
      setStatus(nextStatus);
      form.setFieldValue('enabled', checked);
      message.success(checked ? t('Telegram Bot enabled') : t('Telegram Bot disabled'));
    } catch (err: any) {
      message.error(err?.message || t('Operation failed'));
    } finally {
      setToggling(false);
    }
  };

  const handleTestConnection = async () => {
    setTesting(true);
    try {
      const currentValues = form.getFieldsValue(true) as TelegramBotFormValues;
      const payload = formValuesToConfig(currentValues);
      if (!payload.bot_token) {
        message.error(t('Please input Telegram Bot Token'));
        return;
      }
      const result = await testTelegramBot(payload);
      message.success(result.message);
    } catch (err: any) {
      message.error(err?.message || t('Connection test failed'));
    } finally {
      setTesting(false);
    }
  };

  const handleRestart = async () => {
    setRestarting(true);
    try {
      const nextStatus = await restartTelegramBot();
      setStatus(nextStatus);
      message.success(t('Telegram Bot restarted'));
    } catch (err: any) {
      message.error(err?.message || t('Operation failed'));
    } finally {
      setRestarting(false);
    }
  };

  const openSessionModal = () => {
    const apiId = (form.getFieldValue('api_id') || '').trim();
    const apiHash = (form.getFieldValue('api_hash') || '').trim();
    if (!apiId || !apiHash) {
      message.warning(t('Please fill in API ID and API Hash first'));
      return;
    }
    setSessionStep('phone');
    setSessionLoginId('');
    setSessionCode('');
    setSessionPassword('');
    setSessionModalOpen(true);
  };

  const handleSendSessionCode = async () => {
    const apiId = Number((form.getFieldValue('api_id') || '').trim());
    const apiHash = (form.getFieldValue('api_hash') || '').trim();
    if (!Number.isInteger(apiId) || apiId <= 0 || !apiHash) {
      message.error(t('Please fill in API ID and API Hash first'));
      return;
    }
    if (!sessionPhone.trim()) {
      message.error(t('Please input phone number in international format'));
      return;
    }
    setSessionBusy(true);
    try {
      const res = await sendTelegramUserCode({
        api_id: apiId,
        api_hash: apiHash,
        phone: sessionPhone.trim(),
        proxy_protocol: form.getFieldValue('proxy_protocol') || '',
        proxy_host: (form.getFieldValue('proxy_host') || '').trim(),
        proxy_port: form.getFieldValue('proxy_port') ?? null,
        proxy_username: (form.getFieldValue('proxy_username') || '').trim(),
        proxy_password: form.getFieldValue('proxy_password') || '',
      });
      setSessionLoginId(res.login_id);
      setSessionStep('code');
      message.success(t('Verification code sent to your Telegram account'));
    } catch (err: any) {
      message.error(err?.message || t('Operation failed'));
    } finally {
      setSessionBusy(false);
    }
  };

  const handleVerifySessionCode = async () => {
    if (!sessionCode.trim()) {
      message.error(t('Please input verification code'));
      return;
    }
    setSessionBusy(true);
    try {
      const res = await verifyTelegramUserCode({
        login_id: sessionLoginId,
        code: sessionCode.trim(),
        password: sessionPassword,
      });
      form.setFieldValue('user_session_string', res.session_string);
      setSessionModalOpen(false);
      message.success(
        t('User session generated for {user}. Remember to click Save.', {
          user: res.username ? `@${res.username}` : String(res.user_id ?? 'account'),
        }),
      );
    } catch (err: any) {
      message.error(err?.message || t('Operation failed'));
    } finally {
      setSessionBusy(false);
    }
  };

  const statusTag = () => {
    const state = status?.state ?? 'stopped';
    const map: Record<TelegramBotStatus['state'], { color: string; label: string }> = {
      running: { color: 'success', label: t('Running') },
      starting: { color: 'processing', label: t('Starting') },
      stopped: { color: 'default', label: t('Stopped') },
      error: { color: 'error', label: t('Error') },
    };
    const item = map[state];
    return <Tag color={item.color}>{item.label}</Tag>;
  };

  const modeLabel = () => {
    if (!status || status.mode === 'none') return '-';
    return status.mode === 'mtproto' ? t('MTProto (up to 4 GB)') : t('Bot API (up to 20 MB)');
  };

  const transferColumns: ColumnsType<TelegramTransferRecord> = [
    {
      title: t('File Name'),
      dataIndex: 'filename',
      ellipsis: true,
    },
    {
      title: t('Target Path'),
      dataIndex: 'target_path',
      ellipsis: true,
    },
    {
      title: t('Size'),
      width: 110,
      render: (_, record) => formatBytes(record.bytes_total ?? record.bytes_done),
    },
    {
      title: t('Status'),
      dataIndex: 'status',
      width: 100,
      render: (st: TelegramTransferRecord['status'], record) => {
        const colorMap: Record<TelegramTransferRecord['status'], string> = {
          pending: 'default',
          running: 'processing',
          success: 'success',
          failed: 'error',
          cancelled: 'warning',
          skipped: 'default',
        };
        const tag = <Tag color={colorMap[st]}>{st}</Tag>;
        return record.error ? <Tooltip title={record.error}>{tag}</Tooltip> : tag;
      },
    },
  ];

  if (initialLoading) {
    return <Skeleton active paragraph={{ rows: 10 }} />;
  }

  return (
    <div className="fx-telegram-bot-settings">
      <SettingsSection
        title={t('Telegram Bot')}
        action={
          <Space size={8} align="center">
            {statusTag()}
            <Switch
              checked={Boolean(watchEnabled)}
              loading={toggling}
              disabled={saving}
              onChange={handleToggleEnabled}
              aria-label={t('Enable Telegram Bot')}
            />
          </Space>
        }
      >
        <Space orientation="vertical" size={16} style={{ width: '100%' }}>
          {status?.state === 'error' && status.last_error && (
            <Alert type="error" showIcon title={status.last_error} />
          )}
          {watchEnabled && !splitList(watchAllowedUsers).length && (
            <Alert
              type="warning"
              showIcon
              title={t('Allowed Users is empty. Anyone who finds your bot can transfer files to Foxel.')}
            />
          )}
          <Descriptions
            className="fx-settings-descriptions"
            column={1}
            size="small"
            items={[
              {
                key: 'account',
                label: t('Bot Account'),
                children: status?.bot_username ? `@${status.bot_username}` : (status?.bot_id ? String(status.bot_id) : '-'),
              },
              {
                key: 'mode',
                label: t('Transfer Mode'),
                children: modeLabel(),
              },
              {
                key: 'user_session',
                label: t('Restricted Content Session'),
                children: status?.user_client_connected
                  ? <Tag color="success">{t('Connected')} ({status.user_username ? `@${status.user_username}` : 'OK'})</Tag>
                  : <Typography.Text type="secondary">{t('Not configured')}</Typography.Text>,
              },
              {
                key: 'target_dir',
                label: t('Default Save Directory'),
                children: <code>{status?.target_dir || '/'}</code>,
              },
              {
                key: 'stats',
                label: t('Transfer Statistics'),
                children: t('Active: {active} · Completed: {completed} · Failed: {failed}', {
                  active: status?.active_tasks ?? 0,
                  completed: status?.completed_tasks ?? 0,
                  failed: status?.failed_tasks ?? 0,
                }),
              },
            ]}
          />
          <Space wrap>
            <Button icon={<ApiOutlined />} loading={testing} onClick={handleTestConnection}>
              {t('Test Connection')}
            </Button>
            <Button icon={<SyncOutlined />} loading={restarting} disabled={!watchEnabled} onClick={handleRestart}>
              {t('Restart Bot')}
            </Button>
            <Button icon={<ReloadOutlined />} loading={statusLoading} onClick={() => refreshStatus(false)}>
              {t('Refresh')}
            </Button>
          </Space>
        </Space>
      </SettingsSection>

      <SettingsSection title={t('Bot & Directory Configuration')}>
        <Form<TelegramBotFormValues>
          form={form}
          layout="vertical"
          className="fx-settings-form"
          onFinish={handleSave}
        >
          <Form.Item name="enabled" hidden valuePropName="checked">
            <Switch />
          </Form.Item>

          <Form.Item
            name="bot_token"
            label={t('Bot Token')}
            extra={t('Obtain a Bot Token from @BotFather on Telegram.')}
            rules={[{ required: true, whitespace: true, message: t('Please input Telegram Bot Token') }]}
          >
            <Input.Password size="large" placeholder="123456789:ABCdefGHIjklMNO..." autoComplete="off" />
          </Form.Item>

          <Form.Item
            name="target_dir"
            label={t('Save Directory')}
            extra={t('Default destination folder in Foxel virtual file system (can be changed anytime in chat via /dir).')}
            rules={[{ required: true, whitespace: true, message: t('Please input target directory') }]}
          >
            <Input
              size="large"
              placeholder="/telegram"
              addonAfter={
                <Tooltip title={t('Select Folder')}>
                  <Button
                    type="text"
                    size="small"
                    icon={<FolderOpenOutlined />}
                    aria-label={t('Select Folder')}
                    onClick={() => setPathModalOpen(true)}
                  />
                </Tooltip>
              }
            />
          </Form.Item>

          <Form.Item
            name="conflict_strategy"
            label={t('Duplicate File Handling')}
          >
            <Select
              size="large"
              options={[
                { value: 'rename', label: t('Auto rename (e.g. file (1).ext)') },
                { value: 'overwrite', label: t('Overwrite existing file') },
                { value: 'skip', label: t('Skip existing file') },
              ]}
            />
          </Form.Item>

          <Form.Item
            name="auto_create_dir"
            label={t('Auto Create Directory')}
            extra={t('Automatically create missing target folders in Foxel when transferring files.')}
            valuePropName="checked"
            className="fx-settings-toggle"
          >
            <Switch />
          </Form.Item>

          <Form.Item
            name="auto_delete"
            label={t('Auto Delete Source Message')}
            extra={t('Delete the original Telegram message after a file is saved (requires Delete Messages permission in groups).')}
            valuePropName="checked"
            className="fx-settings-toggle"
          >
            <Switch />
          </Form.Item>

          <Form.Item
            name="max_concurrency"
            label={t('Max Concurrent Transfers')}
            extra={t('Number of files that can be streamed simultaneously (1–10).')}
          >
            <InputNumber min={1} max={10} size="large" />
          </Form.Item>

          <Form.Item
            name="allowed_users"
            label={t('Allowed Users')}
            extra={t('Comma-separated Telegram usernames (without @) or numeric user IDs allowed to use the bot.')}
          >
            <Input size="large" placeholder="alice, bob, 123456789" />
          </Form.Item>

          <Form.Item
            name="allowed_chats"
            label={t('Allowed Chats (Optional)')}
            extra={t('Optional comma-separated group/chat IDs (e.g. -1001234567890). Leave blank to allow private chats and all groups.')}
          >
            <Input size="large" placeholder="-1001234567890" />
          </Form.Item>

          <div className="fx-settings-section" style={{ paddingTop: 24, borderTop: '1px solid var(--ant-color-border-secondary)' }}>
            <h3>{t('MTProto & Restricted Content (Optional)')}</h3>
            <Typography.Paragraph type="secondary" className="fx-settings-note" style={{ marginBottom: 12 }}>
              {t('Configure API ID and API Hash (from my.telegram.org) to enable Telethon MTProto streaming for Telegram files up to 4 GB (actual limits depend on the target storage). Known-size files can be transferred without local temporary files when the storage supports streaming. Add a User Session String to also transfer restricted channel/group content via t.me links.')}
            </Typography.Paragraph>

            <Form.Item name="api_id" label="API ID" extra={t('From my.telegram.org (optional; enables files > 20 MB up to 4 GB).')}>
              <Input size="large" placeholder="12345678" autoComplete="off" />
            </Form.Item>

            <Form.Item name="api_hash" label="API Hash" extra={t('From my.telegram.org.')}>
              <Input.Password size="large" autoComplete="off" />
            </Form.Item>

            <Form.Item
              name="user_session_string"
              label={t('User Session String')}
              extra={t('Optional Telethon StringSession for transferring restricted content via https://t.me/... links and /links.')}
            >
              <Input.Password
                size="large"
                autoComplete="off"
                addonAfter={
                  <Tooltip title={t('Generate Session')}>
                    <Button
                      type="text"
                      size="small"
                      icon={<KeyOutlined />}
                      onClick={openSessionModal}
                    >
                      {t('Generate')}
                    </Button>
                  </Tooltip>
                }
              />
            </Form.Item>
          </div>

          <Collapse
            ghost
            className="fx-settings-collapse"
            items={[
              {
                key: 'proxy',
                label: t('Proxy Settings (Optional)'),
                children: (
                  <>
                    <Form.Item name="proxy_protocol" label={t('Proxy Protocol')}>
                      <Select
                        size="large"
                        options={[
                          { value: '', label: t('None') },
                          { value: 'socks5', label: 'SOCKS5' },
                          { value: 'http', label: 'HTTP' },
                        ]}
                      />
                    </Form.Item>
                    {watchProxyProtocol && (
                      <>
                        <Form.Item name="proxy_host" label={t('Proxy Host')}>
                          <Input size="large" placeholder="127.0.0.1" />
                        </Form.Item>
                        <Form.Item name="proxy_port" label={t('Proxy Port')}>
                          <InputNumber min={1} max={65535} size="large" placeholder="1080" />
                        </Form.Item>
                        <Form.Item name="proxy_username" label={t('Proxy Username')}>
                          <Input size="large" placeholder={t('Optional')} autoComplete="off" />
                        </Form.Item>
                        <Form.Item name="proxy_password" label={t('Proxy Password')}>
                          <Input.Password size="large" placeholder={t('Optional')} autoComplete="off" />
                        </Form.Item>
                      </>
                    )}
                  </>
                ),
              },
            ]}
          />

          <Form.Item className="fx-settings-save">
            <Space>
              <Button icon={<ApiOutlined />} loading={testing} onClick={handleTestConnection}>
                {t('Test Connection')}
              </Button>
              <Button type="primary" htmlType="submit" loading={saving} icon={<SaveOutlined />}>
                {t('Save')}
              </Button>
            </Space>
          </Form.Item>
        </Form>
      </SettingsSection>

      <SettingsSection title={t('Recent Transfers & Commands')}>
        <Collapse
          ghost
          className="fx-settings-collapse"
          items={[
            {
              key: 'recent',
              label: t('Recent Transfers ({count})', { count: status?.recent_transfers?.length ?? 0 }),
              children: (
                <Table
                  size="small"
                  rowKey="task_id"
                  columns={transferColumns}
                  dataSource={status?.recent_transfers ?? []}
                  pagination={{ pageSize: 5 }}
                  scroll={{ x: 'max-content' }}
                />
              ),
            },
            {
              key: 'commands',
              label: t('Bot Commands Reference'),
              children: (
                <pre className="fx-mcp-config">
                  <code>
                    {[
                      '/start                  - Show bot status and current directory',
                      '/dir                    - Show current Foxel save directory',
                      '/dir <path>             - Change save directory (/path or subdir)',
                      '/dir temp <path>        - Set temporary directory for next transfer',
                      '/dir temp cancel        - Cancel temporary directory',
                      '/dir reset              - Reset directory to Foxel default',
                      '/ls [path]              - List folders in Foxel',
                      '/url <http_url>         - Stream file from HTTP(S) URL to Foxel',
                      '/links <t.me_link> <n>  - Batch transfer n consecutive messages',
                      '/autoDelete             - Toggle auto-deleting original message',
                      '/status                 - Show active transfers and progress',
                      '/cancel <id|all>        - Cancel active transfer(s)',
                      '/help                   - Show help message',
                    ].join('\n')}
                  </code>
                </pre>
              ),
            },
          ]}
        />
      </SettingsSection>

      <PathSelectorModal
        open={pathModalOpen}
        mode="directory"
        initialPath={form.getFieldValue('target_dir') || '/'}
        onCancel={() => setPathModalOpen(false)}
        onOk={(selectedPath) => {
          form.setFieldValue('target_dir', selectedPath);
          setPathModalOpen(false);
        }}
      />

      <Modal
        open={sessionModalOpen}
        title={t('Generate Telegram User Session')}
        onCancel={() => setSessionModalOpen(false)}
        footer={null}
        destroyOnHidden
      >
        <Space orientation="vertical" size={16} style={{ width: '100%' }}>
          <Typography.Text type="secondary">
            {t('Sign in with your Telegram account to generate a Telethon StringSession for transferring restricted channel/group content via t.me links.')}
          </Typography.Text>

          {sessionStep === 'phone' ? (
            <>
              <div>
                <Typography.Text strong>{t('Phone Number')}</Typography.Text>
                <Input
                  style={{ marginTop: 6 }}
                  value={sessionPhone}
                  onChange={(e) => setSessionPhone(e.target.value)}
                  placeholder="+8613800138000"
                  disabled={sessionBusy}
                />
              </div>
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                <Button onClick={() => setSessionModalOpen(false)}>{t('Cancel')}</Button>
                <Button type="primary" loading={sessionBusy} onClick={handleSendSessionCode}>
                  {t('Send Verification Code')}
                </Button>
              </div>
            </>
          ) : (
            <>
              <div>
                <Typography.Text strong>{t('Verification Code')}</Typography.Text>
                <Input
                  style={{ marginTop: 6 }}
                  value={sessionCode}
                  onChange={(e) => setSessionCode(e.target.value)}
                  placeholder="12345"
                  disabled={sessionBusy}
                />
              </div>
              <div>
                <Typography.Text strong>{t('2FA Password (Optional)')}</Typography.Text>
                <Input.Password
                  style={{ marginTop: 6 }}
                  value={sessionPassword}
                  onChange={(e) => setSessionPassword(e.target.value)}
                  placeholder={t('Only required if two-step verification is enabled')}
                  disabled={sessionBusy}
                />
              </div>
              <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
                <Button onClick={() => setSessionStep('phone')} disabled={sessionBusy}>
                  {t('Back')}
                </Button>
                <Button type="primary" loading={sessionBusy} onClick={handleVerifySessionCode}>
                  {t('Verify & Fill Session')}
                </Button>
              </div>
            </>
          )}
        </Space>
      </Modal>
    </div>
  );
}
