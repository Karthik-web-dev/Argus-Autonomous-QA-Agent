import React from "react";
import { createRoot } from "react-dom/client";
import App from "./App";
import "@/lib/theme";
import "./styles/themes.css";

const root = document.getElementById("root");
if (!root) throw new Error("Root element #root was not found");

createRoot(root).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
