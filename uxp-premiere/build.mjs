import esbuild from "esbuild";
import fs from "fs";
import path from "path";

const dist = path.resolve("dist");
fs.mkdirSync(dist, { recursive: true });

await esbuild.build({
  entryPoints: ["src/main.ts"],
  bundle: true,
  platform: "browser",
  format: "cjs",
  target: ["es2020"],
  external: ["premierepro", "uxp"],
  outfile: path.join(dist, "bundle.js"),
  sourcemap: false,
});

for (const file of ["manifest.json", "index.html", "styles.css"]) {
  fs.copyFileSync(file, path.join(dist, file));
}

console.log("UXP bundle built -> dist/");
