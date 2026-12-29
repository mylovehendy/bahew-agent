import React from "react";
import { Alert, Button, Card, Space } from "antd";

interface ErrorBoundaryState {
  hasError: boolean;
  errorMessage: string;
}

export class ErrorBoundary extends React.Component<
  { children: React.ReactNode },
  ErrorBoundaryState
> {
  constructor(props: { children: React.ReactNode }) {
    super(props);
    this.state = { hasError: false, errorMessage: "" };
  }

  static getDerivedStateFromError(error: unknown): ErrorBoundaryState {
    return {
      hasError: true,
      errorMessage: error instanceof Error ? error.message : String(error),
    };
  }

  render() {
    if (this.state.hasError) {
      return (
        <Card style={{ margin: 24 }}>
          <Space direction="vertical" size={12} style={{ width: "100%" }}>
            <Alert
              type="error"
              showIcon
              message="页面渲染发生异常"
              description={this.state.errorMessage || "未知前端错误"}
            />
            <Space>
              <Button
                type="primary"
                onClick={() => {
                  this.setState({ hasError: false, errorMessage: "" });
                }}
              >
                重试渲染
              </Button>
              <Button onClick={() => window.location.reload()}>刷新页面</Button>
            </Space>
          </Space>
        </Card>
      );
    }
    return this.props.children;
  }
}
