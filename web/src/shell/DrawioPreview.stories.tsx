import type { Meta, StoryObj } from "@storybook/react-vite";
import checkout from "./__fixtures__/checkout.drawio?raw";
import { DrawioPreview } from "./DrawioPreview";

const meta = {
  title: "Components/Shell/DrawioPreview",
  component: DrawioPreview,
  parameters: { layout: "fullscreen" },
  decorators: [
    (Story) => (
      <div className="h-[80vh] w-full">
        <Story />
      </div>
    ),
  ],
} satisfies Meta<typeof DrawioPreview>;

export default meta;
type Story = StoryObj<typeof meta>;

export const Pages: Story = {
  args: { content: checkout, path: "docs/checkout.drawio" },
};

export const NotADiagram: Story = {
  args: { content: "<svg/>", path: "docs/broken.drawio" },
};
