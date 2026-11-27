/* 底景视频清单。由 scripts/build_weather_video.py 生成，不要手改。
 *
 * luma 是 ffmpeg signalstats 量出的平均亮度（YAVG，0~255）。
 * 页面用 baseLuma / luma 换算增益，让六段素材在自己那一档天象下
 * 落到同一个观感亮度上——否则「多云」（121）和「雪」（171）切换时
 * 整页会突然亮一截。夜间素材本身只有 29，增益自然很大，
 * 因为时段表里夜间还会再压一次。
 *
 * w/h 是产物实际分辨率。测试盯着它：降到 720p 在页面上只表现为
 * 「有点糊」，不会报错，只能靠这个数拦住。
 *
 * src 尾部的 ?v= 是文件大小。换素材时路径不变，浏览器会拿缓存里的
 * 旧片（用户强刷才看得到新的），带上大小就能让 URL 跟着内容变。
 */
window.WEATHER_VIDEO_MANIFEST = {
  baseLuma: 145,
  clips: {
    clear:     { luma: 148.7, w: 2560, h: 1440, src: '/static/video/clear.mp4?v=1666830', poster: '/static/video/poster/clear.jpg?v=46309' },
    partly:    { luma: 121.1, w: 2560, h: 1440, src: '/static/video/partly.mp4?v=5418253', poster: '/static/video/poster/partly.jpg?v=39634' },
    overcast:  { luma: 146.4, w: 2560, h: 1440, src: '/static/video/overcast.mp4?v=4533001', poster: '/static/video/poster/overcast.jpg?v=53823' },
    fog:       { luma: 109.0, w: 2560, h: 1440, src: '/static/video/fog.mp4?v=3899616', poster: '/static/video/poster/fog.jpg?v=22584' },
    snow:      { luma: 171.2, w: 2560, h: 1440, src: '/static/video/snow.mp4?v=5571140', poster: '/static/video/poster/snow.jpg?v=165561' },
    night:     { luma: 28.7, w: 2560, h: 1440, src: '/static/video/night.mp4?v=3710450', poster: '/static/video/poster/night.jpg?v=56866' }
  }
};
