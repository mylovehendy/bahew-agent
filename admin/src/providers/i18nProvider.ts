import type { I18nProvider } from "@refinedev/core";

const ZH_MESSAGES: Record<string, string> = {
  "pages.login.title": "登录 SaaS Agent 管理后台",
  "pages.login.signin": "登录",
  "pages.login.signup": "注册开发者账号",
  "pages.login.divider": "或",
  "pages.login.fields.email": "邮箱",
  "pages.login.fields.password": "密码",
  "pages.login.buttons.submit": "登录",
  "pages.login.buttons.forgotPassword": "忘记密码？",
  "pages.login.buttons.noAccount": "还没有账号？",
  "buttons.create": "新建",
  "buttons.save": "保存",
  "buttons.edit": "编辑",
  "buttons.delete": "删除",
  "buttons.show": "详情",
  "buttons.refresh": "刷新",
  "buttons.cancel": "取消",
  "buttons.confirm": "确认操作？",
  "buttons.logout": "退出登录",
  "notifications.success": "操作成功",
  "notifications.error": "操作失败",
  "notifications.createSuccess": "创建成功",
  "notifications.editSuccess": "更新成功",
  "notifications.deleteSuccess": "删除成功",
};

export const i18nProvider: I18nProvider = {
  translate: (key: string, options?: unknown, defaultMessage?: string) => {
    if (ZH_MESSAGES[key]) {
      return ZH_MESSAGES[key];
    }
    if (typeof options === "string") {
      return options;
    }
    return defaultMessage ?? key;
  },
  changeLocale: async () => undefined,
  getLocale: () => "zh-CN",
};
