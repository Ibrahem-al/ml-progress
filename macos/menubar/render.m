// Development only, not part of the app: draws the bar item and the menu into PNGs, in light and dark, without showing anything on the
// screen. The menu is laid out by AppKit's own (private) menu item views, so it looks as it does when it is open.
//   clang -fobjc-arc -Wno-everything render.m -framework AppKit -o /tmp/render && /tmp/render <folder>
// With --icon <folder.iconset> it draws the app's icon instead (then: iconutil -c icns -o AppIcon.icns <folder.iconset>).
#define RENDER
#include "main.m"
#import <objc/message.h>
#define CALL(type, ...) ((type(*)(id, SEL, ##__VA_ARGS__))objc_msgSend)

static void png(NSView *v, NSSize z, NSColor *back, NSString *path) {
  NSBitmapImageRep *drawn = [v bitmapImageRepForCachingDisplayInRect:v.bounds];
  [v cacheDisplayInRect:v.bounds toBitmapImageRep:drawn];
  NSBitmapImageRep *out = [[NSBitmapImageRep alloc] initWithBitmapDataPlanes:NULL pixelsWide:z.width * 2 pixelsHigh:z.height * 2 bitsPerSample:8 samplesPerPixel:4
                                                                    hasAlpha:YES isPlanar:NO colorSpaceName:NSCalibratedRGBColorSpace bytesPerRow:0 bitsPerPixel:0];
  out.size = z;
  [NSGraphicsContext saveGraphicsState];
  NSGraphicsContext.currentContext = [NSGraphicsContext graphicsContextWithBitmapImageRep:out];
  [back set]; NSRectFill(NSMakeRect(0, 0, z.width, z.height));
  NSImage *i = [[NSImage alloc] initWithSize:z];
  [i addRepresentation:drawn];
  [i drawInRect:NSMakeRect(0, 0, z.width, z.height)];
  [NSGraphicsContext restoreGraphicsState];
  [[out representationUsingType:NSBitmapImageFileTypePNG properties:@{}] writeToFile:path atomically:YES];
}
static NSWindow *window(NSSize z, BOOL dark) {
  NSWindow *w = [[NSWindow alloc] initWithContentRect:NSMakeRect(0, 0, z.width, z.height) styleMask:NSWindowStyleMaskBorderless backing:NSBackingStoreBuffered defer:NO];
  w.appearance = [NSAppearance appearanceNamed:dark ? NSAppearanceNameDarkAqua : NSAppearanceNameAqua];
  w.releasedWhenClosed = NO;
  return w;
}
static NSView *menuView(NSMenu *m, NSMenuItem *lit, BOOL dark, NSSize *size, NSWindow **keep) {
  id impl = CALL(id)(m, NSSelectorFromString(@"_cocoaImpl"));
  id vc = CALL(id, id)([NSClassFromString(@"_NSContextMenuViewController") alloc], NSSelectorFromString(@"initWithContextMenuImpl:"), impl);
  (void)[vc view];
  for (NSString *q in @[@"_updateAdditionalSizeAttributes", @"_populateMenuPresentationIfNeeded", @"_prepareForPresentation"]) CALL(void)(impl, NSSelectorFromString(q));
  CGFloat wide = 0, high = 0, h[64];
  for (NSInteger k = 0; k < m.numberOfItems; k++) high += h[k] = CALL(double, long)(impl, NSSelectorFromString(@"preferredViewHeightForMenuItemAtIndex:"), k);
  for (NSMenuItem *i in m.itemArray) wide = MAX(wide, i.attributedTitle ? i.attributedTitle.size.width : [i.title sizeWithAttributes:@{NSFontAttributeName: [NSFont menuFontOfSize:0]}].width);
  *size = NSMakeSize(ceil(wide) + 28 + 40, high + 10);
  NSWindow *w = *keep = window(*size, dark);
  CGFloat y = high + 5;
  for (NSInteger k = 0; k < m.numberOfItems; k++) {
    NSMenuItem *i = [m itemAtIndex:k];
    NSView *v = CALL(id, id, id, id)(impl, NSSelectorFromString(@"_makeItemViewForMenuItem:filterQuery:appearanceOverride:"), i, nil, nil);
    y -= h[k];
    v.frame = NSMakeRect(0, y, size->width, h[k]);
    if (i == lit) {
      NSBox *b = [[NSBox alloc] initWithFrame:NSInsetRect(v.frame, 5, 0)];
      b.boxType = NSBoxCustom; b.borderWidth = 0; b.cornerRadius = 8; b.fillColor = NSColor.selectedContentBackgroundColor;
      [w.contentView addSubview:b];
    }
    [w.contentView addSubview:v];
    if (i == lit) CALL(void, BOOL)(v, NSSelectorFromString(@"setHighlighted:"), YES);
    [v layoutSubtreeIfNeeded];
  }
  return w.contentView;
}

static void appIcon(NSString *dir) {
  [NSFileManager.defaultManager createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:nil];
  for (NSNumber *n in @[@16, @32, @128, @256]) for (int k = 1; k <= 2; k++) {
    CGFloat px = n.intValue * k;
    NSBitmapImageRep *b = [[NSBitmapImageRep alloc] initWithBitmapDataPlanes:NULL pixelsWide:px pixelsHigh:px bitsPerSample:8 samplesPerPixel:4 hasAlpha:YES isPlanar:NO
                                                              colorSpaceName:NSCalibratedRGBColorSpace bytesPerRow:0 bitsPerPixel:0];
    NSGraphicsContext.currentContext = [NSGraphicsContext graphicsContextWithBitmapImageRep:b];
    [[NSAffineTransform transform] set];
    NSAffineTransform *t = [NSAffineTransform transform]; [t scaleBy:px / 1024]; [t concat];
    NSBezierPath *tile = [NSBezierPath bezierPathWithRoundedRect:NSMakeRect(100, 100, 824, 824) xRadius:186 yRadius:186];
    [[[NSGradient alloc] initWithStartingColor:[NSColor colorWithSRGBRed:0.20 green:0.52 blue:1 alpha:1] endingColor:[NSColor colorWithSRGBRed:0.03 green:0.30 blue:0.86 alpha:1]] drawInBezierPath:tile angle:-90];
    for (int part = 0; part < 2; part++) {
      NSBezierPath *a = [NSBezierPath bezierPath];
      [a appendBezierPathWithArcWithCenter:NSMakePoint(512, 512) radius:230 startAngle:90 endAngle:part ? 90 - 360 * 0.68 : -270 clockwise:YES];
      a.lineWidth = 84; a.lineCapStyle = NSLineCapStyleRound;
      [[NSColor.whiteColor colorWithAlphaComponent:part ? 1 : 0.28] set];
      [a stroke];
    }
    [[b representationUsingType:NSBitmapImageFileTypePNG properties:@{}] writeToFile:[NSString stringWithFormat:@"%@/icon_%@x%@%s.png", dir, n, n, k == 2 ? "@2x" : ""] atomically:YES];
  }
}

int main(int argc, char **argv) {
  @autoreleasepool {
    if (argc > 2 && !strcmp(argv[1], "--icon")) { appIcon(@(argv[2])); return 0; }
    NSString *dir = argc > 1 ? @(argv[1]) : @".";
    [[NSApplication sharedApplication] setActivationPolicy:NSApplicationActivationPolicyProhibited];
    double t = now();
    NSString *why = @"Fine-tunes the small model on the cleaned data to see whether the new tokenizer helps with rare words. If it does, the full run uses it.";
    NSDictionary *a = @{@"id": @"a", @"label": @"Fine-tune small model, new tokenizer", @"state": @"running", @"progress": @0.62, @"step": @12400, @"total_steps": @20000,
                        @"backend": @"mac", @"session_name": @"Tokenizer study", @"updated_at": @(t - 2), @"running_since": @(t - 2900), @"explanation": why, @"compute_s": @2890, @"reason": NSNull.null};
    NSDictionary *b = @{@"id": @"b", @"label": @"Evaluate checkpoints 10 to 40 on the held-out split", @"state": @"running", @"progress": @0.07, @"step": @2, @"total_steps": @30,
                        @"backend": @"kaggle", @"session_name": @"Evaluation", @"updated_at": @(t - 30), @"running_since": @(t - 700), @"explanation": why, @"compute_s": @690, @"reason": NSNull.null};
    NSDictionary *c = @{@"id": @"c", @"label": @"Build the web dashboard", @"state": @"running", @"backend": @"mac", @"session_name": @"Dashboard", @"updated_at": @(t - 40),
                        @"running_since": @(t - 41), @"reason": NSNull.null};
    NSDictionary *d = @{@"id": @"d", @"label": @"Pretrain on public texts", @"state": @"needs_relaunch", @"progress": @0.41, @"step": @4100, @"total_steps": @10000,
                        @"backend": @"colab", @"session_name": @"Pretraining", @"updated_at": @(t - 4000), @"explanation": why, @"reason": NSNull.null};
    NSDictionary *e = @{@"id": @"e", @"label": @"Render the talk's animation", @"state": @"paused", @"progress": @0.88, @"step": @1056, @"total_steps": @1200,
                        @"backend": @"mac", @"session_name": @"Talk", @"updated_at": @(t - 4000), @"reason": @"user"};
    NSDictionary *f = @{@"id": @"w1", @"label": @"Film a few scenes", @"state": @"running", @"backend": @"mac", @"session_name": @"Film", @"updated_at": @(t - 700), @"running_since": @(t - 700), @"explanation": why, @"reason": NSNull.null};
    NSDictionary *g = @{@"id": @"w2", @"label": @"Compare the two tokenizers", @"state": @"paused", @"backend": @"mac", @"session_name": @"Tokenizer study", @"updated_at": @(t - 900), @"running_since": @(t - 900), @"reason": @"guard"};
    NSArray *cases = @[@[@"queue", @[f, a, g, c], @2, @1], @[@"one", @[a], @0, @0], @[@"several", @[a, b, c], @2, @0], @[@"nototal", @[c], @0, @0], @[@"attention", @[a, d, e], @1, @1], @[@"none", @[], @0, @0],
                       @[@"down", @[], @0, @0], @[@"paused", @[e], @0, @1], @[@"early", @[b], @0, @0], @[@"needs", @[d], @0, @0]];
    for (int dark = 0; dark < 2; dark++) {
      NSColor *back = [NSColor colorWithSRGBRed:dark ? 0.15 : 0.95 green:dark ? 0.15 : 0.95 blue:dark ? 0.16 : 0.96 alpha:1];
      NSWindow *strip = window(NSMakeSize(cases.count * 100, 24), dark);
      CGFloat x = 0;
      for (NSArray *k in cases) {
        App *app = [App new];
        app->button = [[NSClassFromString(@"NSStatusBarButton") alloc] initWithFrame:NSMakeRect(x + 5, 0, 90, 24)];
        app->button.bordered = NO;
        [strip.contentView addSubview:app->button];
        x += 100;
        [app show];
        app->known = YES; app->mode = [k[0] isEqual:@"down"] ? DOWN : POLL;
        app->queued = [k[2] intValue]; app->paused = [k[3] intValue];
        [app setValue:@43 forKey:@"cpu"];
        [app setValue:[NSSet setWithArray:@[@"w1", @"w2"]] forKey:@"waiting"];      // their leases are queued
        [app have:k[1]];
        printf("%s: '%s' %s\n", [k[0] UTF8String], app->button.title.UTF8String, app->button.accessibilityLabel.UTF8String);
        app->isOpen = YES;
        [app fill];
        for (int lit = 0; lit < ([k[1] count] ? 2 : 1); lit++) {
          NSMenuItem *first = lit ? [app itemOf:app->jobs[0]] : nil;
          if (lit) [app menu:app->menu willHighlightItem:first];
          NSSize z; NSWindow *w;
          NSView *v = menuView(app->menu, first, dark, &z, &w);
          png(v, z, back, [NSString stringWithFormat:@"%@/menu-%@%s-%s.png", dir, k[0], lit ? "-selected" : "", dark ? "dark" : "light"]);
          if (lit) {
            NSMenu *sub = first.submenu;
            [app offer:app->jobs[0] in:sub];
            v = menuView(sub, nil, dark, &z, &w);
            png(v, z, back, [NSString stringWithFormat:@"%@/submenu-%@-%s.png", dir, k[0], dark ? "dark" : "light"]);
          }
        }
      }
      [strip.contentView layoutSubtreeIfNeeded];
      png(strip.contentView, strip.frame.size, back, [NSString stringWithFormat:@"%@/bar-%s.png", dir, dark ? "dark" : "light"]);
    }
  }
  return 0;
}
