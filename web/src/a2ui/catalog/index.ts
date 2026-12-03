import {
  createBasicCatalogFunctions,
  OpenUrlImplementation,
} from "@a2ui/web_core/catalogs/basic/v1";

import { createReactCatalog } from "@/a2ui/reactCatalog";

import { Button } from "./Button";
import { Card } from "./Card";
import { CheckBox } from "./CheckBox";
import { ChoicePicker } from "./ChoicePicker";
import { Column } from "./Column";
import { DateTimeInput } from "./DateTimeInput";
import { Divider } from "./Divider";
import { Icon } from "./Icon";
import { OMNIGENT_CATALOG_ID } from "./ids";
import { List } from "./List";
import { Row } from "./Row";
import { Slider } from "./Slider";
import { Tabs } from "./Tabs";
import { Text } from "./Text";
import { TextField } from "./TextField";

export { OMNIGENT_CATALOG_ID };

// The basic functions, without openUrl: the host's URL policy owns navigation.
const FUNCTIONS = createBasicCatalogFunctions().filter(
  (implementation) => implementation !== OpenUrlImplementation,
);

/** Omnigent's A2UI catalog: the basic-subset profile drawn with Omnigent components. */
export const omnigentCatalog = createReactCatalog(
  OMNIGENT_CATALOG_ID,
  [
    Text,
    Icon,
    Row,
    Column,
    List,
    Card,
    Tabs,
    Divider,
    Button,
    CheckBox,
    TextField,
    DateTimeInput,
    ChoicePicker,
    Slider,
  ],
  FUNCTIONS,
);
