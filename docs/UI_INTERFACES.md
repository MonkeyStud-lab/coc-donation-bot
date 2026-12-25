# Harbor web interface

Harbor is the only web interface, with black translucent panels, cobalt actions,
brass highlights, and a solid black background. There is no web theme selector.
Legacy desktop theme preferences stay separate.

Panels use ordinary CSS backgrounds: 78% opaque near-black for content and 82%
for navigation. Text, controls, logs, and game video remain native browser content.
No WebGL canvas, refraction renderer, page snapshots, blur, or scroll-driven
rendering is used. Rounded corners follow the panels themselves.

Reduced transparency, increased contrast, and forced colors use opaque panels.
Text contrast is checked against both bright and dark backdrop extremes. Page
switching has no animation, and clicking the current page preserves unsaved settings.

The previous illustration is archived in `assets/harbor-abstract.jpg` outside
the web bundle. The dashboard loads no background image.

Run `pnpm --dir web test` and `pnpm --dir web run build`. Use the isolated web
preview to check responsive layouts, native controls, and scrolling. Include
right-hand corners in screenshots when checking panel boundaries.

Design craft follows [Unslop](https://heydamir.design/unslop), by Damir Sokolovsky
(@heydamir), CC BY 4.0, and Apple's readability and accessibility principles.
