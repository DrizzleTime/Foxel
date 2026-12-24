import request from './client';

export type TelegramConflictStrategy = 'rename' | 'overwrite' | 'skip';
export type TelegramProxyProtocol = '' | 'socks5' | 'http';

export interface TelegramBotConfig {
  enabled: boolean;
  bot_token: string;
  api_id: number | null;
  api_hash: string;
  user_session_string: string;
  target_dir: string;
  allowed_users: string[];
  allowed_chats: string[];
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

export interface TelegramTransferRecord {
  task_id: string;
  source: 'telegram_file' | 'telegram_link' | 'url';
  filename: string;
  target_path: string;
  chat_id?: string | null;
  sender?: string | null;
  status: 'pending' | 'running' | 'success' | 'failed' | 'cancelled' | 'skipped';
  bytes_done: number;
  bytes_total?: number | null;
  error?: string | null;
  created_at: string;
  finished_at?: string | null;
}

export interface TelegramBotStatus {
  enabled: boolean;
  running: boolean;
  state: 'stopped' | 'starting' | 'running' | 'error';
  mode: 'none' | 'mtproto' | 'bot_api';
  bot_username?: string | null;
  bot_id?: number | null;
  user_client_connected: boolean;
  user_username?: string | null;
  target_dir: string;
  active_tasks: number;
  completed_tasks: number;
  failed_tasks: number;
  last_error?: string | null;
  started_at?: string | null;
  recent_transfers: TelegramTransferRecord[];
}

export interface TelegramBotTestResult {
  ok: boolean;
  mode: 'mtproto' | 'bot_api';
  bot_username?: string | null;
  bot_id?: number | null;
  target_dir_exists: boolean;
  user_session_valid?: boolean | null;
  user_username?: string | null;
  message: string;
}

export interface UserSessionSendCodePayload {
  api_id: number;
  api_hash: string;
  phone: string;
  proxy_protocol: TelegramProxyProtocol;
  proxy_host: string;
  proxy_port: number | null;
  proxy_username: string;
  proxy_password: string;
}

export interface UserSessionVerifyPayload {
  login_id: string;
  code: string;
  password?: string;
}

export interface UserSessionVerifyResult {
  session_string: string;
  username?: string | null;
  user_id?: number | null;
}

export async function getTelegramBotConfig() {
  return request<TelegramBotConfig>('/telegram-bot/config');
}

export async function updateTelegramBotConfig(config: TelegramBotConfig) {
  return request<TelegramBotStatus>('/telegram-bot/config', {
    method: 'PUT',
    json: config,
  });
}

export async function getTelegramBotStatus() {
  return request<TelegramBotStatus>('/telegram-bot/status');
}

export async function startTelegramBot() {
  return request<TelegramBotStatus>('/telegram-bot/start', { method: 'POST' });
}

export async function stopTelegramBot() {
  return request<TelegramBotStatus>('/telegram-bot/stop', { method: 'POST' });
}

export async function restartTelegramBot() {
  return request<TelegramBotStatus>('/telegram-bot/restart', { method: 'POST' });
}

export async function testTelegramBot(config?: TelegramBotConfig) {
  return request<TelegramBotTestResult>('/telegram-bot/test', {
    method: 'POST',
    json: config ? { config } : {},
  });
}

export async function sendTelegramUserCode(payload: UserSessionSendCodePayload) {
  return request<{ login_id: string; phone: string }>('/telegram-bot/user-session/send-code', {
    method: 'POST',
    json: payload,
  });
}

export async function verifyTelegramUserCode(payload: UserSessionVerifyPayload) {
  return request<UserSessionVerifyResult>('/telegram-bot/user-session/verify', {
    method: 'POST',
    json: payload,
  });
}
